"""Sentry (#60): off without a DSN; a crash is one event tagged with client and request_id,
without the request's body, cookies or Authorization header."""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from fastapi.testclient import TestClient
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from zm_api import sentry
from zm_api.context import ClientCtx, Resolver
from zm_api.main import create_app
from zm_api.registry import Client

from .conftest import bearer, token


class Captured(Transport):
    """Keeps events in memory instead of sending them: tests run offline."""

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        super().__init__(options)
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        if (event := envelope.get_event()) is not None:
            self.events.append(event)


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Iterator[Captured]:
    monkeypatch.setenv("SENTRY_DSN_API", "https://public@o0.ingest.sentry.io/1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "abc123")
    transport = Captured()
    assert sentry.init(transport=transport)
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


def test_no_dsn_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SENTRY_DSN_API", raising=False)
    assert sentry.init() is False
    assert not sentry_sdk.get_client().is_active()


def test_a_crash_is_one_event_with_client_and_request_id_and_no_secrets(
    captured: Captured, rows: dict[str, Client]
) -> None:
    async def lookup(slug: str) -> Client | None:
        return rows.get(slug)

    app = create_app(resolver=Resolver(lookup))

    @app.post("/app/probe/boom")
    async def boom(body: dict[str, str], ctx: ClientCtx) -> None:
        raise RuntimeError("boom")

    # made at run time: the event's source context lines show this file's literals
    jwt, password, session = token(), uuid.uuid4().hex, uuid.uuid4().hex
    r = TestClient(app).post(
        "/app/probe/boom",
        json={"password": password},
        headers={**bearer(jwt), "Cookie": f"session={session}", "X-Request-Id": "req-1"},
    )
    assert r.status_code == 500

    assert not sentry_sdk.get_client().should_send_default_pii()
    [event] = captured.events
    assert event["tags"]["client"] == "pilot-local"
    assert event["tags"]["request_id"] == "req-1"
    assert event["environment"] == "test" and event["release"] == "abc123"
    assert event["exception"]["values"][-1]["value"] == "boom"
    request = event["request"]
    assert "data" not in request and "cookies" not in request
    assert {k.lower() for k in request["headers"]}.isdisjoint({"authorization", "cookie"})
    sent = repr(event)
    assert password not in sent and session not in sent and jwt not in sent
