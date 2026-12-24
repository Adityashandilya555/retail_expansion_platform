"""The outbox routes (#361, #472) without a database: the owner's only, 404 for no client. The
listing itself runs on a real vault in test_outbox_integration.py."""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import outbox
from zm_api.context import Resolver
from zm_api.main import create_app
from zm_api.registry import Client

from .conftest import bearer, token
from .test_publish_unit import FakePlatform, FakeRegistry


@pytest.fixture
def api(rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch) -> TestClient:
    async def get_client(_conn: Any, by: str, value: Any) -> Client | None:
        return next((r for r in rows.values() if (by, value) == ("id", r.id)), None)

    monkeypatch.setattr(outbox, "get_client", get_client)
    app = create_app(resolver=Resolver(FakeRegistry(rows)))
    app.state.platform = FakePlatform()
    return TestClient(app)


PATHS = pytest.mark.parametrize("path", ["rehearsal/outbox", "mail"])


@PATHS
def test_only_the_owner_reads_the_outbox(
    api: TestClient, rows: dict[str, Client], path: str
) -> None:
    path = f"/owner/clients/{rows['pilot-local'].id}/{path}"
    assert api.get(path, headers=bearer(token("client"))).status_code == 403


@PATHS
def test_no_such_client_is_a_404(api: TestClient, path: str) -> None:
    path = f"/owner/clients/{uuid.uuid4()}/{path}"
    response = api.get(path, headers=bearer(token("owner", client=None)))
    assert (response.status_code, response.json()["detail"]) == (404, "No such client")
