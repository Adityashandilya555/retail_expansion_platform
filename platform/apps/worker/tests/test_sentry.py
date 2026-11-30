"""Sentry (#60): a failed provisioning step reaches Sentry tagged with its client and step, and
its secrets stay redacted."""

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from zm_api import sentry
from zm_worker.provision import runner
from zm_worker.provision.runner import Context, Settings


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


def supabase_project(ctx: Context) -> None:
    raise RuntimeError(f"Management API said no to {ctx.secrets['zm_api_password']}")


def test_a_failed_step_is_an_event_with_client_and_step(captured: Captured) -> None:
    ctx = Context(
        client_id="00000000-0000-0000-0000-000000000001",
        slug="pilot",
        settings=Settings("t", "org", "ap-southeast-1", "micro", "zm-test-"),
        secrets={"zm_api_password": "s3cret-api-pw"},
        mgmt=httpx.Client(),
        http=httpx.Client(),
        persist_secrets=lambda _: None,
        persist_columns=lambda _: None,
        heartbeat=lambda: None,
    )
    assert runner.attempt(supabase_project, ctx, attempts=0)[0] == "pending"

    [event] = captured.events
    assert event["tags"]["client"] == "pilot"
    assert event["tags"]["step"] == "supabase_project"
    assert "s3cret-api-pw" not in repr(event)
