"""The out-of-office sweep's wiring (#232): one client failing doesn't stop the others, and the
tick and the command run it. What a pass does runs in apps/api/tests/test_delegation_unit.py."""

import asyncio
import logging
from collections import Counter
from types import SimpleNamespace

import pytest

import zm_worker.__main__ as worker_main
from zm_worker import away, reconcile, storage_cleanup

from .test_reconciler import FakeEngine, FakeResolver


def test_one_clients_failure_doesnt_stop_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        SimpleNamespace(slug="broken"),
        SimpleNamespace(slug="pilot"),
        SimpleNamespace(slug="quiet"),
        SimpleNamespace(slug="down"),
    ]
    seen: list[str] = []

    async def fake_ready(conn: object) -> list[SimpleNamespace]:
        return rows

    async def sweep(ctx: SimpleNamespace) -> Counter[str]:
        seen.append(ctx.slug)
        if ctx.slug == "down":
            raise OSError("engine down")
        return Counter(delegated=2) if ctx.slug == "pilot" else Counter()

    monkeypatch.setattr(away, "PlatformRegistry", lambda: SimpleNamespace(engine=FakeEngine))
    monkeypatch.setattr(away, "Resolver", FakeResolver)
    monkeypatch.setattr(away, "ready_clients", fake_ready)
    monkeypatch.setattr(away.delegation, "sweep_away", sweep)
    out = asyncio.run(away.sweep_all())
    assert out == {
        "broken": Counter(error=1),
        "pilot": Counter(delegated=2),
        "quiet": Counter(),
        "down": Counter(error=1),
    }
    assert seen == ["pilot", "quiet", "down"]
    assert FakeResolver.closed


def test_the_tick_and_the_command_run_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    passes: list[str] = []
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "unused")
    monkeypatch.setattr(worker_main, "_last_reconcile", None)
    monkeypatch.setattr(reconcile, "run_once", lambda older_than=120.0: passes.append("reconcile"))
    monkeypatch.setattr(storage_cleanup, "run_once", lambda only=None: {})
    monkeypatch.setattr(away, "run_once", lambda: passes.append("away"))
    worker_main.tick()
    assert passes == ["reconcile", "away"]
    worker_main.main(["away"])
    assert passes[-1] == "away" and len(passes) == 3


def test_a_failing_sweep_is_logged_and_the_loop_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom() -> None:
        raise OSError("registry down")

    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "unused")
    monkeypatch.setattr(worker_main, "_last_reconcile", None)
    monkeypatch.setattr(reconcile, "run_once", lambda older_than=120.0: None)
    monkeypatch.setattr(storage_cleanup, "run_once", lambda only=None: {})
    monkeypatch.setattr(away, "run_once", boom)
    with caplog.at_level(logging.ERROR, logger="zm_worker"):
        worker_main.tick()
    assert "away sweep failed" in [r.getMessage() for r in caplog.records]
