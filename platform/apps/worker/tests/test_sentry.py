"""Sentry (#60) in the worker: a failed provisioning step is one event tagged with its client and
STEPS key, grouped by step, with no other client's breadcrumbs; logged exceptions lose DSN
passwords, tokens and sealed secrets; no trace headers leave."""

import logging
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import psycopg
import pytest
import respx
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from zm_api import sentry
from zm_worker import logs
from zm_worker.provision import runner
from zm_worker.provision.runner import Context, Settings

SETTINGS = Settings("t", "org", "ap-southeast-1", "micro", "zm-test-")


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
    transport = Captured()
    assert sentry.init(transport=transport)
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


def context(slug: str, secrets: dict[str, Any]) -> Context:
    return Context(
        client_id=slug,
        slug=slug,
        settings=SETTINGS,
        secrets=secrets,
        mgmt=httpx.Client(),
        http=httpx.Client(),
        persist_secrets=lambda _: None,
        persist_columns=lambda _: None,
        heartbeat=lambda: None,
    )


def test_a_failed_step_is_one_event_with_client_and_step_and_no_other_clients_breadcrumbs(
    captured: Captured, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)  # info lines are breadcrumbs, as in the worker (LOG_LEVEL=info)
    first, second = f"a-{uuid.uuid4().hex}", f"b-{uuid.uuid4().hex}"
    password = uuid.uuid4().hex
    contexts = {first: context(first, {}), second: context(second, {"zm_api_password": password})}
    claims = iter([(first, "bucket", 0, "lease"), (second, "supabase_project", 0, "lease")])
    monkeypatch.setattr(runner, "claim", lambda *_: next(claims))
    monkeypatch.setattr(runner, "open_context", lambda _conn, client_id, *_: contexts[client_id])
    monkeypatch.setattr(runner, "_exec", lambda *_: (1,))

    def fine(ctx: Context) -> None:
        logging.getLogger("zm_worker.provision").info("made the bucket of %s", ctx.slug)

    def boom(ctx: Context) -> None:  # not named after its STEPS key: the tag is the key
        raise RuntimeError(f"Management API said no to {ctx.secrets['zm_api_password']}")

    steps = {"bucket": fine, "supabase_project": boom}
    assert runner.run_one(None, steps, SETTINGS, None, None)  # type: ignore[arg-type]
    assert runner.run_one(None, steps, SETTINGS, None, None)  # type: ignore[arg-type]

    [event] = captured.events
    assert event["tags"]["client"] == second
    assert event["tags"]["step"] == "supabase_project"
    assert event["fingerprint"] == ["step-failed", "supabase_project"]
    sent = repr(event)
    assert first not in sent and password not in sent


def test_a_step_that_fails_in_the_database_leaves_no_value(
    captured: Captured, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue 703: not in the log, in Sentry or in what the console shows of the step."""
    typed = "asha@example.com"

    def step(_ctx: Context) -> None:
        error = psycopg.errors.UniqueViolation(f"DETAIL: Key (email)=({typed}) already exists.")
        raise error

    status, last_error, _ = runner.attempt(step, context("pilot", {}), 0)
    assert status == "pending" and last_error == "SQLSTATE 23505"
    line = logs.JsonFormatter().format(caplog.records[-1])
    assert "in step" in line and "UniqueViolation: SQLSTATE 23505" in line
    for written in (line.split("raise error")[-1], repr(captured.events), last_error):
        assert typed not in written


def test_logged_exceptions_reach_sentry_without_secrets(captured: Captured) -> None:
    password, token = uuid.uuid4().hex, "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
    sealed = "gAAAAA" + uuid.uuid4().hex * 2
    dsn = f"postgresql://zm_api:{password}@aws-0.pooler.supabase.com:5432/postgres"
    try:  # an httpx / psycopg error text that repeats what it was given
        raise httpx.ConnectError(f"can't reach {dsn} (Authorization: Bearer {token})")
    except httpx.ConnectError:
        logging.getLogger("zm_worker.reconcile").exception(
            "reconcile failed: %s", sealed, extra={"client": "pilot"}
        )

    [event] = captured.events
    assert event["tags"]["client"] == "pilot"
    assert "zm_api:***@aws-0.pooler" in event["exception"]["values"][-1]["value"]
    sent = repr(event)
    assert password not in sent and token not in sent and sealed not in sent


@respx.mock
def test_no_trace_headers_leave_for_other_services(captured: Captured) -> None:
    route = respx.get("https://api.supabase.com/v1/projects").respond(200, json=[])
    httpx.get("https://api.supabase.com/v1/projects")
    assert not {"sentry-trace", "baggage"} & set(route.calls.last.request.headers)
