from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

import zm_worker.__main__ as worker_main
from zm_api import archives, junk, pauses, reassign
from zm_worker import (
    away,
    external_tasks,
    history_size,
    relay,
    schedules,
    storage_limits,
    working_days,
)


@pytest.fixture(autouse=True)
def no_history_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker starts the engine history reading (S3-60): never against a real registry in
    these tests (test_history_size.py calls `measure` and `measure_all` itself)."""
    monkeypatch.setattr(history_size, "run_once", lambda only=None, due_only=False: {})


@pytest.fixture(autouse=True)
def no_storage_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Likewise the upload limits (issue 752; test_storage_limits.py calls the functions itself)."""
    monkeypatch.setattr(storage_limits, "answer_once", lambda: 0)
    monkeypatch.setattr(storage_limits, "measure_once", lambda: 0)


@pytest.fixture(autouse=True)
def no_relay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker starts the warehouse relay (#50): never against a real database in these tests
    (test_relay.py calls `relay_client` itself)."""
    monkeypatch.setattr(relay, "run_once", lambda full=False: {})


@pytest.fixture(autouse=True)
def no_away(monkeypatch: pytest.MonkeyPatch) -> None:
    """The out-of-office sweep (#232) runs on the reconcile tick: never against a real registry
    in these tests (test_away.py calls `sweep_all` itself)."""
    monkeypatch.setattr(away, "run_once", lambda: {})


@pytest.fixture(autouse=True)
def no_external(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker starts the external task loop (#223): never against a real registry in these
    tests (test_external_tasks.py calls the handlers itself)."""
    monkeypatch.setattr(external_tasks, "run_once", lambda: {})


@pytest.fixture(autouse=True)
def no_moves(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """No case of the fake databases is on its way to another release (issue 844)."""
    if request.node.get_closest_marker("integration"):
        return
    from zm_api import migration

    async def nothing(*_: object) -> dict[str, object]:
        return {}

    for name in ("on_the_way", "read_ahead", "as_it_is"):
        monkeypatch.setattr(migration, name, nothing)


@pytest.fixture(autouse=True)
def no_more_time(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody gave a step of the fake databases more time (issue 720)."""
    if request.node.get_closest_marker("integration"):
        return
    from zm_api import more_time

    async def none(*_: object) -> list[object]:
        return []

    async def nothing(*_: object) -> dict[str, object]:
        return {}

    monkeypatch.setattr(more_time, "open_rows", none)
    monkeypatch.setattr(more_time, "agreed_dues", nothing)


@pytest.fixture(autouse=True)
def lock_free(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody is changing a case of the fake databases (issue 858), one per process instance."""
    if request.node.get_closest_marker("integration"):
        return

    async def cases_of(_ctx: Any, found: list[dict[str, Any]]) -> dict[str, Any]:
        return {t["id"]: SimpleNamespace(id=t["processInstanceId"]) for t in found}

    @asynccontextmanager
    async def moving(ctx: Any, *_: object) -> AsyncIterator[Any]:
        async with ctx.db.connect() as held:
            yield held

    monkeypatch.setattr(working_days, "_cases_of", cases_of)
    monkeypatch.setattr(reassign, "moving", moving)


@pytest.fixture(autouse=True)
def no_archives(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake databases hold no case that was archived (#555)."""
    if request.node.get_closest_marker("integration"):
        return

    async def none(*_: object) -> dict[str, object]:
        return {}

    async def nothing(*_: object) -> int:
        return 0

    async def counted(*_: object) -> Counter[str]:
        return Counter()

    monkeypatch.setattr(pauses, "of_client", none)
    monkeypatch.setattr(pauses, "of_instances", none)
    monkeypatch.setattr(archives, "sweep", nothing)
    monkeypatch.setattr(junk, "carry_on", counted)


@pytest.fixture(autouse=True)
def no_schedules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Date rules and schedules (issue 246) run hourly on the tick: never against a real registry
    in these tests (test_schedules.py calls `date_rules` and `schedules` itself)."""
    monkeypatch.setattr(schedules, "run_once", lambda now=None: {})
    monkeypatch.setattr(worker_main, "_last_schedule", None)
