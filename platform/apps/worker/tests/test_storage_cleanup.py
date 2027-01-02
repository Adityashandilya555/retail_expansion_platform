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
from zm_api import tasks
from zm_worker import reconcile, storage_cleanup

NOW = datetime(2026, 11, 30, 3, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=2)
NEW = NOW - timedelta(minutes=1)
OPS = ("pending", "rejected", "unclaimed", "objects", "orphans")


@pytest.fixture(autouse=True)
def restored(monkeypatch: pytest.MonkeyPatch) -> dict[str, set[str]]:
    """The clients whose database went back in time (issue 701): seen before, or seen just now."""
    found: dict[str, set[str]] = {"before": set(), "now": set()}

    async def held(_platform: Any) -> set[str]:
        return found["before"]

    async def watch(ctx: Any, _platform: Any) -> bool:
        return getattr(getattr(ctx, "client", None), "slug", "") in found["now"]

    monkeypatch.setattr(storage_cleanup.marks, "held", held)
    monkeypatch.setattr(storage_cleanup.marks, "watch", watch)
    return found


@pytest.fixture(autouse=True)
def ended(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The clients whose drafts of ended steps a pass ended (issue 478)."""
    seen: list[Any] = []

    async def end_closed(ctx: Any) -> int:
        seen.append(ctx)
        return 0

    monkeypatch.setattr(storage_cleanup.step_drafts, "end_closed", end_closed)
    return seen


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
        if sql.startswith("select pg_advisory_xact_lock("):
            assert params == {"k": tasks.FILES_LOCK}
            return Result([])
        if sql.startswith("delete from app.files"):
            assert params is not None
            gone = [r for r in self.rows if r.version is None and r.created_at < params["cutoff"]]
            if "app.comments" in sql:  # a file a comment attaches is kept
                gone = [r for r in gone if not getattr(r, "commented", False)]
            if "app.task_delegations d join operaton.act_ru_task" in sql:  # its step is open
                gone = [r for r in gone if not getattr(r, "answered", False)]
            if "app.step_drafts" in sql:  # issue 478: an open step's saved answers name it
                gone = [r for r in gone if not getattr(r, "drafted", False)]
            self.rows = [r for r in self.rows if r not in gone]
            return Result(gone)
        assert sql == "select key from app.files"
        return Result(self.rows)


class Bucket:
    """The Storage calls the pass makes, from memory: object name → created at; `url` and `key`
    say which Storage it is (the real one's base URL and `apikey` header)."""

    def __init__(
        self,
        objects: dict[str, datetime],
        url: str = "https://pilot.supabase.co/storage/v1/",
        key: str = "pilot-service-key",
    ) -> None:
        self.objects, self.bucket = objects, "files"
        self.http = SimpleNamespace(base_url=url, headers={"apikey": key})

    async def list_objects(self, prefix: str) -> list[tuple[str, datetime]]:
        return [(k, t) for k, t in sorted(self.objects.items()) if k.startswith(prefix)]

    async def delete_many(self, keys: list[str]) -> int:
        return sum(self.objects.pop(k, None) is not None for k in keys)


def clean(rows: list[SimpleNamespace], objects: dict[str, datetime]) -> tuple[Counter, Any]:
    client = SimpleNamespace(slug="pilot")
    ctx = SimpleNamespace(client=client, db=Vault(rows), storage=Bucket(objects))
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


def test_a_file_a_comment_attaches_is_kept_though_it_has_no_version() -> None:
    """#250: comment files are never versioned; `app.comments.file_ids` keeps them."""
    kept, lost = "cases/MX-0001/comment/comment/1-note.pdf", "cases/MX-0001/comment/comment/2-x.pdf"
    attached = row(kept, "confirmed", OLD)
    attached.commented = True
    done, ctx = clean([attached, row(lost, "confirmed", OLD)], {kept: OLD, lost: OLD})
    assert done == counts(unclaimed=1, objects=1)
    assert [r.key for r in ctx.db.rows] == [kept] and list(ctx.storage.objects) == [kept]


def test_a_file_in_a_colleagues_answer_is_kept_while_its_step_is_open() -> None:
    kept, lost = "cases/MX-0001/t/f/1-answer.pdf", "cases/MX-0001/t/f/2-replaced.pdf"
    answer = row(kept, "confirmed", OLD)
    answer.answered = True
    done, ctx = clean([answer, row(lost, "confirmed", OLD)], {kept: OLD, lost: OLD})
    assert done == counts(unclaimed=1, objects=1)
    assert [r.key for r in ctx.db.rows] == [kept] and list(ctx.storage.objects) == [kept]


def test_a_file_only_a_draft_names_is_kept_even_while_the_engine_is_down(
    monkeypatch: pytest.MonkeyPatch, ended: list[Any]
) -> None:
    """Issue 478: until its step ends; when the engine can't say, every draft keeps its files and
    the rest of the pass goes on."""
    kept, lost = "cases/MX-0001/t/f/1-draft.pdf", "cases/MX-0001/t/f/2-replaced.pdf"

    def rows() -> list[SimpleNamespace]:
        draft = row(kept, "confirmed", OLD)
        draft.drafted = True
        return [draft, row(lost, "confirmed", OLD)]

    done, ctx = clean(rows(), {kept: OLD, lost: OLD})
    assert ended == [ctx] and done == counts(unclaimed=1, objects=1)
    assert list(ctx.storage.objects) == [kept]

    async def down(_: Any) -> int:
        raise RuntimeError("no engine")

    monkeypatch.setattr(storage_cleanup.step_drafts, "end_closed", down)
    done, ctx = clean(rows(), {kept: OLD, lost: OLD})
    assert done == counts(unclaimed=1, objects=1) and list(ctx.storage.objects) == [kept]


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
    assert order[0] == "objects after 2 statement(s)"
    # exclusively, against submits recording a submission (tasks._hold holds it shared)
    assert vault.statements[0] == "select pg_advisory_xact_lock(hashtext(:k))"
    assert vault.statements[1].startswith("delete from app.files f where f.version is null")
    assert asyncio.run(storage_cleanup.clean(ctx, NOW)) == counts()


def test_without_the_sweep_only_rows_and_their_objects_go() -> None:
    key, orphan = "cases/MX-0001/t/f/1-stale.pdf", "cases/MX-0002/t/f/2-other-clients.pdf"
    ctx = SimpleNamespace(
        db=Vault([row(key, "pending", OLD)]), storage=Bucket({key: OLD, orphan: OLD})
    )
    done = asyncio.run(storage_cleanup.clean(ctx, NOW, sweep=False))
    assert done == counts(pending=1, objects=1) and list(ctx.storage.objects) == [orphan]
    assert "select key from app.files" not in ctx.db.statements


# --- every client ----------------------------------------------------------------------------


class FakeEngine:
    def connect(self) -> "FakeEngine":
        return self

    async def __aenter__(self) -> "FakeEngine":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


def install(monkeypatch: pytest.MonkeyPatch, contexts: dict[str, Any]) -> dict[str, Any]:
    """The registry's ready clients, in order: slug → its context, or None for one whose
    context fails to open (vault down)."""

    async def ready(conn: object) -> list[SimpleNamespace]:
        return [SimpleNamespace(slug=s) for s in contexts]

    def open_context(r: SimpleNamespace) -> SimpleNamespace:
        ctx = contexts[r.slug]
        if ctx is None:
            raise OSError("vault down")

        async def aclose() -> None:
            ctx.closed = True

        ctx.aclose, ctx.closed = aclose, False
        return ctx

    async def aclose() -> None:
        closed.append("registry")

    closed: list[str] = []
    registry = SimpleNamespace(engine=FakeEngine, aclose=aclose)
    monkeypatch.setattr(storage_cleanup, "PlatformRegistry", lambda: registry)
    monkeypatch.setattr(storage_cleanup, "ready_clients", ready)
    monkeypatch.setattr(storage_cleanup, "open_context", open_context)
    return {"registry closed": closed, **contexts}


def client(rows: list[SimpleNamespace], objects: dict[str, datetime], **bucket: str) -> Any:
    return SimpleNamespace(db=Vault(rows), storage=Bucket(objects, **bucket))


SECRET = "cases/MX-0001/t/f/1-secret-name.pdf"
STRAY = "cases/MX-0009/t/f/9-stray.pdf"


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """pilot with a stale upload and an orphan, and qsr-local without Storage (D11)."""
    pilot = client([row(SECRET, "pending", OLD)], {SECRET: OLD, STRAY: OLD})
    return install(monkeypatch, {"pilot": pilot, "qsr-local": SimpleNamespace(storage=None)})


def test_each_client_with_storage_is_cleaned(
    clients: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="zm_worker")
    out = asyncio.run(storage_cleanup.clean_all(now=NOW))
    assert out == {
        "pilot": counts(pending=1, objects=1, orphans=1),
        "qsr-local": Counter(),  # no Storage: skipped, its vault never opened (it has none)
    }
    assert clients["pilot"].closed and clients["qsr-local"].closed
    assert clients["registry closed"] == ["registry"]
    lines = [r for r in caplog.records if r.name == "zm_worker.storage_cleanup"]
    pilot = [(r.__dict__["op"], r.__dict__["deleted"]) for r in lines if r.client == "pilot"]
    assert pilot == [(op, int(op in {"pending", "objects", "orphans"})) for op in OPS]
    assert "storage cleanup pending: 1 deleted" in [r.getMessage() for r in lines]
    everything = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "secret-name" not in everything and "cases/" not in everything
    assert "pilot-service-key" not in everything


def test_one_client_only(clients: dict[str, Any]) -> None:
    assert asyncio.run(storage_cleanup.clean_all("pilot", NOW)) == {
        "pilot": counts(pending=1, objects=1, orphans=1)
    }


def test_one_client_failing_doesnt_stop_the_others(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pilot = client([row(SECRET, "pending", OLD)], {SECRET: OLD, STRAY: OLD})
    install(monkeypatch, {"broken": None, "pilot": pilot})
    caplog.set_level(logging.ERROR, logger="zm_worker")
    out = asyncio.run(storage_cleanup.clean_all(now=NOW))
    assert out == {"broken": Counter(error=1), "pilot": counts(pending=1, objects=1, orphans=1)}
    assert [(r.getMessage(), r.client) for r in caplog.records] == [
        ("storage cleanup failed", "broken")
    ]
    # with --client, another client's failure isn't this run's error
    assert asyncio.run(storage_cleanup.clean_all("pilot", NOW)) == {"pilot": counts()}


def test_a_bucket_two_clients_share_gets_no_orphan_sweep(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """provision-local gives every local client but qsr-local the Supabase CLI's Storage and its
    bucket `files`: one's committed versions have no row in the other's vault (S3-D1). Found by
    URL, or by service key when the same Storage has two URLs (from the host and from a
    container). A client with a bucket of its own still sweeps."""
    shared = {"key": "cli-service-key"}
    mine, theirs, its_own = (
        "cases/MX-0001/t/f/1-pilot-v1.pdf",
        "cases/MX-0001/t/f/2-demo-v1.pdf",
        "cases/MX-0003/t/f/3-orphan.pdf",
    )
    stale = "cases/MX-0002/t/f/4-stale.pdf"
    objects = {mine: OLD, theirs: OLD, stale: OLD}  # one bucket, seen by both
    contexts = {
        "pilot-local": client(
            [row(mine, "confirmed", OLD, 1), row(stale, "pending", OLD)],
            objects,
            url="http://127.0.0.1:54321/storage/v1/",
            **shared,
        ),
        "demo-local": client(
            [row(theirs, "confirmed", OLD, 1)],
            objects,
            url="http://host.docker.internal:54321/storage/v1/",
            **shared,
        ),
        "cloud": client([], {its_own: OLD}),
    }
    install(monkeypatch, contexts)
    caplog.set_level(logging.INFO, logger="zm_worker")
    out = asyncio.run(storage_cleanup.clean_all(now=NOW))
    assert out == {
        "pilot-local": counts(pending=1, objects=1),  # its own rows still go
        "demo-local": counts(),
        "cloud": counts(orphans=1),
    }
    assert sorted(contexts["pilot-local"].storage.objects) == sorted([mine, theirs])
    skipped = [r.client for r in caplog.records if "orphan sweep skipped" in r.getMessage()]
    assert skipped == ["pilot-local", "demo-local"]
    # the same by URL alone (two keys, one URL)
    contexts["demo-local"].storage.http.headers["apikey"] = "another-key"
    contexts["demo-local"].storage.http.base_url = "http://127.0.0.1:54321/storage/v1/"
    assert asyncio.run(storage_cleanup.clean_all("pilot-local", NOW)) == {"pilot-local": counts()}
    assert sorted(contexts["pilot-local"].storage.objects) == sorted([mine, theirs])


# --- schedule and command ----------------------------------------------------------------------


@pytest.fixture
def passes(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The tick and the command, with the pass itself (and the reconciler) faked."""
    calls: list[str | None] = []
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "unused")
    monkeypatch.setattr(worker_main, "_next_cleanup", None)
    monkeypatch.setattr(worker_main, "_retry", {})
    monkeypatch.setattr(worker_main, "_last_reconcile", None)
    monkeypatch.setattr(reconcile, "run_once", lambda older_than=120.0: calls.append("reconcile"))

    def run_once(only: str | None = None) -> dict[str, Counter[str]]:
        calls.append(only)
        return {only or "pilot": Counter(error=1) if only == "broken" else Counter()}

    monkeypatch.setattr(storage_cleanup, "run_once", run_once)
    return calls


def test_the_tick_cleans_after_the_reconciler_at_start_then_once_a_day(
    passes: list[str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(worker_main.time, "monotonic", lambda: now[0])
    worker_main.tick()
    assert passes == ["reconcile", None]  # stuck submissions first
    now[0] += 23 * 3600
    worker_main.tick()
    assert passes == ["reconcile", None, "reconcile"]
    now[0] += 3600
    worker_main.tick()
    assert passes == ["reconcile", None, "reconcile", "reconcile", None]


def test_a_cleanup_that_cant_start_is_logged_and_tried_again_with_the_next_reconciler_pass(
    passes: list[str | None], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    outcomes: list[Exception] = [OSError("registry down")]

    def flaky(only: str | None = None) -> dict[str, Counter[str]]:
        passes.append("cleanup")
        if outcomes:
            raise outcomes.pop(0)
        return {"pilot": Counter()}

    monkeypatch.setattr(storage_cleanup, "run_once", flaky)
    now = [1000.0]
    monkeypatch.setattr(worker_main.time, "monotonic", lambda: now[0])
    with caplog.at_level(logging.ERROR, logger="zm_worker"):
        worker_main.tick()
    assert [r.getMessage() for r in caplog.records] == ["storage cleanup pass failed"]
    now[0] += worker_main.RECONCILE_EVERY
    worker_main.tick()  # a minute later, not a day
    now[0] += worker_main.RECONCILE_EVERY
    worker_main.tick()  # that one worked: the next is a day away
    assert passes == ["reconcile", "cleanup"] * 2 + ["reconcile"]


def test_a_client_whose_cleanup_failed_is_tried_again_alone_an_hour_later(
    passes: list[str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One broken client doesn't re-run every other client's pass (listing their buckets,
    locking their vaults) each minute: only it is tried again, hourly, until it works."""
    outcomes: dict[str | None, list[dict[str, Counter[str]]]] = {
        None: [{"pilot": Counter(), "broken": Counter(error=1)}],
        "broken": [{"broken": Counter(error=1)}, {"broken": Counter()}],
    }
    cleaned: list[str | None] = []

    def run_once(only: str | None = None) -> dict[str, Counter[str]]:
        cleaned.append(only)
        return outcomes[only].pop(0) if outcomes[only] else {"pilot": Counter()}

    monkeypatch.setattr(storage_cleanup, "run_once", run_once)
    now = [1000.0]
    monkeypatch.setattr(worker_main.time, "monotonic", lambda: now[0])

    def at(t: float) -> list[str | None]:
        now[0] = 1000.0 + t
        worker_main.tick()
        return list(cleaned)

    assert at(0) == [None]  # every client at start; broken fails
    assert at(worker_main.RECONCILE_EVERY) == [None]  # not again a minute later
    retry = worker_main.CLEANUP_RETRY
    assert at(retry) == [None, "broken"]  # only broken, an hour later: fails again
    assert at(2 * retry) == [None, "broken", "broken"]  # and again: this one works
    assert at(3 * retry) == [None, "broken", "broken"]  # nothing more until the day is up
    assert at(worker_main.CLEANUP_EVERY) == [None, "broken", "broken", None]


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


@pytest.mark.parametrize("seen", ["before", "now"])
def test_a_client_that_was_restored_is_left_alone(
    clients: dict[str, Any], restored: dict[str, set[str]], seen: str
) -> None:
    """Issue 701: every file uploaded after the restore point would be an orphan."""
    clients["pilot"].client = SimpleNamespace(slug="pilot")
    restored[seen].add("pilot")
    out = storage_cleanup.run_once()
    assert out["pilot"] == Counter(held=1)
    assert set(clients["pilot"].storage.objects) == {SECRET, STRAY}


def test_nothing_is_deleted_while_nobody_can_say_whether_it_was_restored(
    clients: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(_ctx: Any, _platform: Any) -> bool:
        raise OSError("vault down")

    clients["pilot"].client = SimpleNamespace(slug="pilot")
    monkeypatch.setattr(storage_cleanup.marks, "watch", down)
    assert storage_cleanup.run_once()["pilot"] == Counter(held=1)
    assert set(clients["pilot"].storage.objects) == {SECRET, STRAY}
