"""Shared unit-test fixtures: two fake registry rows (pilot-local, qsr-local) and their tokens."""

import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import jwt
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import handovers, reassign, secrets, uniques
from zm_api.registry import Client

JWT_SECRET = "test-jwt-secret-0123456789abcdef0123456789abcdef"
PILOT_URL = "http://operaton-pilot.test:8080/engine-rest"
QSR_URL = "http://operaton-qsr.test:8080/engine-rest"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)


def lock_free(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case's lock is free, and what runs within it uses the test's own fake database."""

    @asynccontextmanager
    async def moving(*_: Any) -> AsyncIterator[None]:
        yield None

    async def hold(*_: Any) -> None:
        return None

    monkeypatch.setattr(reassign, "moving", moving)
    monkeypatch.setattr(reassign, "hold", hold)
    monkeypatch.setattr(uniques, "reserving", moving)
    monkeypatch.setattr(handovers, "on", lambda ctx, held: ctx)


# A request that waits for a second connection while it holds one can stop the whole client: five of
# them hold the vault's pool and wait for each other (#749). These places still do, each for a lock
# or a write that has to outlive what runs within it. By the function that holds the connection:
# which functions may take another meanwhile (None: whatever it runs), and why.
_CASE_START = {
    "cases.visible",
    "imports.start_imported",
    "limits.at_start",
    "tasks._next_seq",
    "tasks._start_case",
    "uniques._seen",
}
NESTED_ON_PURPOSE: dict[str, tuple[set[str] | None, str]] = {
    "uniques.guard": (
        _CASE_START,
        "the locks on the case's unique values last until the case is saved, by a transaction of"
        " its own, and its number is kept even when the start fails",
    ),
    "tasks.start_case": (None, "the idempotency key's lock, around the whole start"),
    "imports.run": (None, "one tab runs an import; each row is saved on its own"),
    "imports.undo_import": (None, "no batch of the import runs meanwhile"),
    "rehearsal.undo_samples": (None, "as the import's undo, by an owner"),
    "agent/loop._claimed": (None, "one turn of a conversation at a time; what it says is kept"),
    "org_moves.finish": (
        {"org_moves._finish"},
        "one finisher at a time; each step moved is recorded on its own",
    ),
    "migration.start": (None, "one move at a time; the move before it is settled on its own"),
    "repair.repair": (
        {"repair._reopen"},
        "the case's lock is held; the new process is linked in a transaction of its own, on a"
        " connection taken before the engine restarts the case",
    ),
    "rehearsal._casting": (None, "one cast is made at a time, by an owner"),
    "tasks.reconcile": ({"reassign.moving"}, "the worker's pass, one task after another"),
}

_held: ContextVar[tuple[tuple[AsyncConnection, str], ...]] = ContextVar("held", default=())
"""The connections the running request took, and where. A task it starts inherits them; two tasks
side by side don't count against each other."""


def _place() -> str:
    """Where the app is: `module.function:line`, innermost first; empty for a test's own code."""
    out: list[str] = []
    frame = sys._getframe(2)
    while frame is not None:
        code = frame.f_code
        if "/zm_api/" in code.co_filename:
            module = code.co_filename.rsplit("/zm_api/", 1)[1].removesuffix(".py")
            out.append(f"{module}.{code.co_name}:{frame.f_lineno}")
        frame = frame.f_back
    return " < ".join(out[:4])


def _function(place: str) -> str:
    return place.split(":", 1)[0]


@pytest.fixture(scope="session")
def _nested() -> Iterator[list[str]]:
    """Each connection the app took while it held another of the same pool."""
    found: list[str] = []
    start = AsyncConnection.start

    async def counted(self: AsyncConnection, is_ctxmanager: bool = False) -> AsyncConnection:
        place = _place()
        held = [(c, p) for c, p in _held.get() if c.sync_connection is not None and not c.closed]
        for conn, holder in held:
            if not holder or not place or conn.engine.pool is not self.engine.pool:
                continue
            allowed, _ = NESTED_ON_PURPOSE.get(_function(holder), (set(), ""))
            if allowed is not None and _function(place) not in allowed:
                found.append(f"{place}\n    while holding the one from {holder}")
        await start(self, is_ctxmanager)
        _held.set((*held, (self, place)))
        return self

    AsyncConnection.start = counted  # type: ignore[method-assign]
    yield found
    AsyncConnection.start = start  # type: ignore[method-assign]


@pytest.fixture(autouse=True)
def nested(_nested: list[str]) -> Iterator[list[str]]:
    """Fails a test in which a request asked for a second connection while it held one (#749)."""
    yield _nested
    found = sorted(set(_nested))
    _nested.clear()
    assert not found, "A second connection was asked for at\n  " + "\n  ".join(found)


@pytest.fixture(autouse=True)
def no_unique_rules(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake databases of the unit tests hold no unique rules (#481): their live release has
    none. `test_uniques_unit` and the tests on a real database read them as the app does."""
    if request.node.get_closest_marker("integration") or "real_uniques" in request.fixturenames:
        return
    from zm_api import uniques

    async def none(*_: object, **__: object) -> list[Any]:
        return []

    async def nothing(*_: object) -> None:
        return None

    monkeypatch.setattr(uniques, "live", none)
    monkeypatch.setattr(uniques, "live_for", none)
    monkeypatch.setattr(uniques, "release", nothing)


@pytest.fixture(autouse=True)
def no_pauses(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake databases hold no case that was ever archived while it ran (#555)."""
    if request.node.get_closest_marker("integration"):
        return
    from zm_api import pauses

    async def none(*_: object) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(pauses, "of_cases", none)
    monkeypatch.setattr(pauses, "by_code", none)


@pytest.fixture(autouse=True)
def no_more_time(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody gave a step of the fake databases more time (issue 720), and none of their steps is
    offered to somebody by name."""
    if request.node.get_closest_marker("integration"):
        return
    from zm_api import more_time, team

    async def none(*_: object) -> list[object]:
        return []

    async def nothing(*_: object) -> dict[str, object]:
        return {}

    monkeypatch.setattr(more_time, "open_rows", none)
    monkeypatch.setattr(team, "_offered_by_name", none)
    monkeypatch.setattr(more_time, "agreed_dues", nothing)


@pytest.fixture(autouse=True)
def no_reworks(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake databases hold no case a repair paused a stage of (issue 550), and no answers saved
    on a step it cancelled."""
    if request.node.get_closest_marker("integration") or "real_reworks" in request.fixturenames:
        return
    from zm_api import rework, step_drafts

    async def none(*_: object) -> None:
        return None

    monkeypatch.setattr(rework, "paused", none)
    monkeypatch.setattr(step_drafts, "unsent", none)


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


@pytest.fixture
def real_reworks() -> None:
    """Asks `no_reworks` to leave them as they are."""


@pytest.fixture
def real_uniques() -> None:
    """Asks `no_unique_rules` to leave `zm_api.uniques` as it is."""


@pytest.fixture(scope="session", autouse=True)
def refuses() -> Iterator[Any]:
    """The build checks (issue 539) never refuse a Publish or a Release here: the tests' small
    flows have no brief and no proof. For the session, since module fixtures publish too."""
    from zm_api import checks

    refuse = checks.refuse
    checks.refuse = lambda *_: None
    yield refuse
    checks.refuse = refuse


@pytest.fixture(autouse=True)
def no_checks(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, refuses: Any
) -> None:
    """The fake databases hold no check settings, passes or roles."""
    from zm_api import checks

    if "real_checks" in request.fixturenames:
        monkeypatch.setattr(checks, "refuse", refuses)
        return
    if request.node.get_closest_marker("integration"):
        return

    async def kept(_conn: object) -> checks.Kept:
        return checks.Kept()

    async def same(ctx: Any, _platform: object) -> Any:
        return ctx

    monkeypatch.setattr(checks, "load", kept)
    monkeypatch.setattr(checks, "fresh", same)
    monkeypatch.setattr(checks, "SOURCES", ())


@pytest.fixture
def real_checks() -> None:
    """Asks `no_checks` to leave `zm_api.checks` as it is."""


@pytest.fixture(scope="session", autouse=True)
def owner_check() -> Iterator[Any]:
    """Every owner a test signs in as is active (issue 679): most have no row. For the session,
    since module fixtures act as owners too."""
    from zm_api import context

    real = context.owner_active

    async def active(*_: object) -> bool:
        return True

    context.owner_active = active
    yield real
    context.owner_active = real


@pytest.fixture
def real_owner_check(owner_check: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The check as the app does it: the owner has a row, and it is active."""
    from zm_api import context

    monkeypatch.setattr(context, "owner_active", owner_check)


@pytest.fixture
def address_unfillable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every type is fillable since S3-55; the #172 check stays for the next new type, so its
    tests make `address` one the app can't fill again."""
    from zm_api import drafts

    monkeypatch.setattr(drafts, "FILLABLE", drafts.FILLABLE - {"address"})


def client_row(slug: str, operaton_url: str, db_host: str, password: str, **changes: Any) -> Client:
    now = datetime(2026, 10, 19, tzinfo=UTC)
    row = Client(
        id=uuid.uuid5(uuid.NAMESPACE_DNS, slug),
        slug=slug,
        name=slug.title(),
        workspace_code=slug.upper(),
        template_key="qsr",
        status="ready",
        supabase_ref=None,
        operaton_url=operaton_url,
        railway_service_id=None,
        bucket="files",
        secrets=secrets.seal(
            {
                "zm_api_dsn": f"postgresql://zm_api:db-{slug}@{db_host}:5432/postgres",
                "service_account_password": password,
            }
        ),
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    return replace(row, **changes)


@pytest.fixture
def rows() -> dict[str, Client]:
    return {
        "pilot-local": client_row("pilot-local", PILOT_URL, "pilot-db", "pilot-pw"),
        "qsr-local": client_row("qsr-local", QSR_URL, "qsr-db", "qsr-pw"),
    }


def token(kind: str = "client", client: str | None = "pilot-local", **claims: Any) -> str:
    payload: dict[str, Any] = {
        "sub": str(uuid.uuid4()),
        "kind": kind,
        # made at import by some modules; the suite can take 20 minutes on a busy runner
        "exp": int(time.time()) + 3600,
    }
    if client is not None:
        payload["client"] = client
    payload.update(claims)
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


def eventually[T](read: Callable[[], T], done: Callable[[T], bool] = bool, wait: float = 20) -> T:
    """`read()` until `done` holds or `wait` seconds pass (then the last read): a stage starts as
    an async job (#261), seconds after the step before it committed."""
    deadline = time.monotonic() + wait
    while not done(got := read()) and time.monotonic() < deadline:
        time.sleep(0.2)
    return got


def with_flow_pages(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` with a list page, its nav item and a case page for each flow missing them (#350):
    Publish refuses a flow nobody can list or open. A test draft adding a flow calls it."""
    from zm_schema import coverage

    apps = doc.setdefault("apps", {})
    pages, nav = apps.setdefault("pages", []), apps.setdefault("nav", [])
    for gap in coverage(doc):
        if gap.rule not in ("flow_list_page", "flow_case_page"):
            continue
        flow = doc["flows"][int(gap.path.removeprefix("flows[").removesuffix("]"))]["key"]
        if gap.rule == "flow_list_page" and not any(p["key"] == f"{flow}_list" for p in pages):
            main = [{"block": "case_table", "props": {"flow": flow}}]
            pages.append({"key": f"{flow}_list", "layout": "standard", "regions": {"main": main}})
            nav.append({"page": f"{flow}_list", "label": flow, "visible_to": ["*"]})
        elif gap.rule == "flow_case_page":
            regions = {
                "header": [{"block": "case_header"}],
                "tasks": [{"block": "case_tasks"}, {"block": "case_comments"}],
            }
            page = {"key": f"{flow}_case", "layout": "case", "flow": flow, "regions": regions}
            pages.append(page)
    return doc
