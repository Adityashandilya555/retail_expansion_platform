"""The storage cleanup (#178) with a fake bucket and a fake vault: what one pass deletes, that a
committed version is never touched, the per-client loop, the daily tick and the one-off command.
The SQL and Storage's own list and batch delete run against the stack in
apps/api/tests/test_files_integration.py (`-m integration`)."""

import asyncio
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import zm_worker.__main__ as worker_main
from zm_worker import reconcile, storage_cleanup

NOW = datetime(2026, 11, 30, 3, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=2)
NEW = NOW - timedelta(minutes=1)
OPS = ("pending", "rejected", "unclaimed", "objects", "orphans")


def row(key: str, status: str, created: datetime, version: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(key=key, status=status, created_at=created, version=version)


class Result:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows

    def all(self) -> list[SimpleNamespace]:
        return self.rows

    def scalars(self) -> list[str]:
        return [r.key for r in self.rows]


class Vault:
    """app.files, from memory: answers the pass's delete and its select of every key."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    def begin(self) -> "Vault":
        return self

    connect = begin

    async def __aenter__(self) -> "Vault":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Result:
        sql = str(statement)
        self.statements.append(sql)
        if sql.startswith("delete from app.files"):
            assert params is not None
            gone = [r for r in self.rows if r.version is None and r.created_at < params["cutoff"]]
            self.rows = [r for r in self.rows if r not in gone]
            return Result(gone)
        assert sql == "select key from app.files"
        return Result(self.rows)


class Bucket:
    """The Storage calls the pass makes, from memory: object name → created at."""

    def __init__(self, objects: dict[str, datetime]) -> None:
        self.objects = objects

    async def list_objects(self, prefix: str) -> list[tuple[str, datetime]]:
        return [(k, t) for k, t in sorted(self.objects.items()) if k.startswith(prefix)]

    async def delete_many(self, keys: list[str]) -> int:
        return sum(self.objects.pop(k, None) is not None for k in keys)


def clean(rows: list[SimpleNamespace], objects: dict[str, datetime]) -> tuple[Counter, Any]:
    ctx = SimpleNamespace(db=Vault(rows), storage=Bucket(objects))
    return asyncio.run(storage_cleanup.clean(ctx, NOW)), ctx


def counts(**deleted: int) -> Counter[str]:
    return Counter({op: deleted.get(op, 0) for op in OPS})


def test_a_stale_pending_row_goes_with_its_object_and_a_fresh_one_stays() -> None:
    stale, fresh = "cases/MX-0001/t/f/1-stale.pdf", "cases/MX-0001/t/f/2-fresh.pdf"
    done, ctx = clean(
        [row(stale, "pending", OLD), row(fresh, "pending", NEW)], {stale: OLD, fresh: NEW}
    )
    assert done == counts(pending=1, objects=1)
    assert [r.key for r in ctx.db.rows] == [fresh] and list(ctx.storage.objects) == [fresh]


def test_a_committed_version_of_any_age_is_untouched() -> None:
    """S3-D1: a row with a version is a submitted or claimed file; it and its object stay."""
    ancient = NOW - timedelta(days=400)
    keys = ["cases/MX-0001/t/dd_report/1-v1.pdf", "start/store_launch/u/site_plan/2-plan.pdf"]
    rows = [row(keys[0], "confirmed", ancient, 1), row(keys[1], "confirmed", ancient, 1)]
    done, ctx = clean(rows, dict.fromkeys(keys, ancient))
    assert done == counts()
    assert ctx.db.rows == rows and list(ctx.storage.objects) == keys


def test_rejected_and_unclaimed_rows_older_than_a_day_go_with_their_objects() -> None:
    """A rejected upload whose delete failed (or whose PUT came late), one whose object is
    already gone, a start upload no case claimed and a task upload never submitted."""
    rows = [
        row("cases/MX-0001/t/f/1-late.pdf", "rejected", OLD),
        row("cases/MX-0001/t/f/2-gone.pdf", "rejected", OLD),
        row("start/store_launch/u/f/3-unclaimed.pdf", "confirmed", OLD),
        row("cases/MX-0001/t/f/4-replaced.pdf", "confirmed", OLD),
        row("cases/MX-0001/t/f/5-rejected-today.pdf", "rejected", NEW),
    ]
    objects = {r.key: r.created_at for r in rows if "gone" not in r.key}
    done, ctx = clean(rows, objects)
    assert done == counts(rejected=2, unclaimed=2, objects=3)
    assert [r.key for r in ctx.db.rows] == ["cases/MX-0001/t/f/5-rejected-today.pdf"]
    assert list(ctx.storage.objects) == ["cases/MX-0001/t/f/5-rejected-today.pdf"]


def test_objects_no_row_references_go_once_older_than_a_day() -> None:
    """A deleted case's objects (its rows went with it, on delete cascade) and a start upload
    whose row was removed go; one still in flight, or outside cases/ and start/, stays."""
    objects = {
        "cases/MX-0002/legal_dd/dd_report/1-v1.pdf": OLD,
        "cases/MX-0002/legal_dd/dd_report/2-v2.pdf": OLD,
        "start/store_launch/u/site_plan/3-plan.pdf": OLD,
        "cases/MX-0003/t/f/4-in-flight.pdf": NEW,
        "elsewhere/5-not-ours.pdf": OLD,
        "cases/MX-0001/t/f/6-kept.pdf": OLD,
    }
    rows = [row("cases/MX-0001/t/f/6-kept.pdf", "confirmed", OLD, 1)]
    done, ctx = clean(rows, objects)
    assert done == counts(orphans=3)
    assert sorted(ctx.storage.objects) == [
        "cases/MX-0001/t/f/6-kept.pdf",
        "cases/MX-0003/t/f/4-in-flight.pdf",
        "elsewhere/5-not-ours.pdf",
    ]


def test_rows_go_before_any_object_and_a_second_pass_deletes_nothing() -> None:
    """Rows first, in the one statement that skips versioned ones: a start claiming an upload
    at the same moment either keeps it or fails, never versions a deleted object."""
    key = "cases/MX-0001/t/f/1-stale.pdf"
    vault, bucket = Vault([row(key, "pending", OLD)]), Bucket({key: OLD, "cases/x/1-o.pdf": OLD})
    order: list[str] = []
    delete = bucket.delete_many

    async def deleting(keys: list[str]) -> int:
        order.append(f"objects after {len(vault.statements)} statement(s)")
        return await delete(keys)

    bucket.delete_many = deleting  # type: ignore[method-assign]
    ctx = SimpleNamespace(db=vault, storage=bucket)
    assert asyncio.run(storage_cleanup.clean(ctx, NOW)) == counts(pending=1, objects=1, orphans=1)
    assert order[0] == "objects after 1 statement(s)"
    assert vault.statements[0].startswith("delete from app.files f where f.version is null")
    assert asyncio.run(storage_cleanup.clean(ctx, NOW)) == counts()


# --- every client ----------------------------------------------------------------------------


class FakeEngine:
    def connect(self) -> "FakeEngine":
        return self

    async def __aenter__(self) -> "FakeEngine":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """pilot with a stale upload, qsr-local without Storage (D11), and broken (vault down)."""
    key = "cases/MX-0001/t/f/1-secret-name.pdf"
    contexts: dict[str, Any] = {
        "pilot": SimpleNamespace(
            db=Vault([row(key, "pending", OLD)]), storage=Bucket({key: OLD}), closed=False
        ),
        "qsr-local": SimpleNamespace(db=None, storage=None, closed=False),
    }

    async def ready(conn: object) -> list[SimpleNamespace]:
        return [SimpleNamespace(slug=s) for s in ("broken", "pilot", "qsr-local")]

    def open_context(r: SimpleNamespace) -> SimpleNamespace:
        if r.slug == "broken":
            raise OSError("vault down")
        ctx = contexts[r.slug]

        async def aclose() -> None:
            ctx.closed = True

        ctx.aclose = aclose
        return ctx

    async def aclose() -> None:
        contexts["registry closed"] = True

    registry = SimpleNamespace(engine=FakeEngine, aclose=aclose)
    monkeypatch.setattr(storage_cleanup, "PlatformRegistry", lambda: registry)
    monkeypatch.setattr(storage_cleanup, "ready_clients", ready)
    monkeypatch.setattr(storage_cleanup, "open_context", open_context)
    return contexts


def test_each_client_with_storage_is_cleaned_and_one_failing_doesnt_stop_the_others(
    clients: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="zm_worker")
    out = asyncio.run(storage_cleanup.clean_all(now=NOW))
    assert out == {
        "broken": Counter(error=1),
        "pilot": counts(pending=1, objects=1),
        "qsr-local": Counter(),  # no Storage: skipped, its vault never opened
    }
    assert clients["pilot"].closed and clients["qsr-local"].closed
    assert clients["registry closed"]
    lines = [r for r in caplog.records if r.name == "zm_worker.storage_cleanup"]
    pilot = [(r.__dict__["op"], r.__dict__["deleted"]) for r in lines if r.client == "pilot"]
    assert pilot == [(op, int(op in {"pending", "objects"})) for op in OPS]
    assert "storage cleanup pending: 1 deleted" in [r.getMessage() for r in lines]
    everything = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "secret-name" not in everything and "cases/" not in everything


def test_one_client_only(clients: dict[str, Any]) -> None:
    assert asyncio.run(storage_cleanup.clean_all("pilot", NOW)) == {
        "pilot": counts(pending=1, objects=1)
    }


# --- schedule and command ----------------------------------------------------------------------


@pytest.fixture
def passes(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The tick and the command, with the pass itself (and the reconciler) faked."""
    calls: list[str | None] = []
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "unused")
    monkeypatch.setattr(worker_main, "_last_cleanup", None)
    monkeypatch.setattr(reconcile, "run_once", lambda older_than=120.0: None)

    def run_once(only: str | None = None) -> dict[str, Counter[str]]:
        calls.append(only)
        return {only or "pilot": Counter(error=1) if only == "broken" else Counter()}

    monkeypatch.setattr(storage_cleanup, "run_once", run_once)
    return calls


def test_the_tick_cleans_at_start_then_once_a_day(
    passes: list[str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(worker_main.time, "monotonic", lambda: now[0])
    worker_main.tick()
    now[0] += 23 * 3600
    worker_main.tick()
    assert passes == [None]
    now[0] += 3600
    worker_main.tick()
    assert passes == [None, None]


@pytest.mark.usefixtures("passes")
def test_a_failing_cleanup_is_logged_and_the_loop_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(only: str | None = None) -> None:
        raise OSError("registry down")

    monkeypatch.setattr(storage_cleanup, "run_once", boom)
    with caplog.at_level(logging.ERROR, logger="zm_worker"):
        worker_main.tick()
    assert [r.getMessage() for r in caplog.records] == ["storage cleanup pass failed"]


def test_the_command_runs_one_pass_for_every_client_or_one(passes: list[str | None]) -> None:
    worker_main.main(["cleanup-storage"])
    worker_main.main(["cleanup-storage", "--client", "pilot"])
    assert passes == [None, "pilot"]
    with pytest.raises(SystemExit) as failed:
        worker_main.main(["cleanup-storage", "--client", "broken"])
    assert failed.value.code == 1


@pytest.mark.usefixtures("passes")
def test_the_command_needs_a_ready_client_and_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage_cleanup, "run_once", lambda only=None: {})
    with pytest.raises(SystemExit) as unknown:
        worker_main.main(["cleanup-storage", "--client", "nobody"])
    assert unknown.value.code == "no ready client 'nobody'"
    monkeypatch.delenv("SECRETS_ENCRYPTION_KEY")
    with pytest.raises(SystemExit) as unset:
        worker_main.main(["cleanup-storage"])
    assert unset.value.code == 2
