"""`/owner/tokens` (#181): an owner's personal access tokens for `/mcp`.

Unit: who may call it. `integration`: the platform database from scripts/dev-up.sh (pg-platform
only).
"""

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from zm_api.context import PlatformRegistry
from zm_api.main import create_app
from zm_api.users import create_owner

from .conftest import bearer, token
from .test_owner_clients import RUN, owner, sql  # noqa: F401 (the migrated platform + an owner)

TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def api(owner: str) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(create_app()) as client:
        client.headers["Authorization"] = f"Bearer {owner}"
        yield client


def _mcp(api: TestClient, raw: str) -> int:
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {raw}"}
    return api.post("/mcp", json=TOOLS_LIST, headers=headers).status_code


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/owner/tokens"),
        ("post", "/owner/tokens"),
        ("delete", f"/owner/tokens/{uuid.uuid4()}"),
    ],
)
def test_an_mcp_token_cant_manage_tokens_and_a_client_user_is_refused(
    method: str, path: str
) -> None:
    api = TestClient(create_app())
    pat = api.request(method, path, json={"name": "x"}, headers=bearer("zmpat_anything"))
    assert pat.status_code == 401  # an MCP token is no sign-in here: it can't mint tokens
    client = api.request(method, path, json={"name": "x"}, headers=bearer(token("client")))
    assert client.status_code == 403


@pytest.mark.integration
def test_a_new_token_shows_once_works_on_mcp_and_is_listed_by_name_only(api: TestClient) -> None:
    made = api.post("/owner/tokens", json={"name": "  Claude  "})
    assert made.status_code == 201
    assert made.headers["cache-control"] == "no-store"
    body = made.json()
    assert body["name"] == "Claude" and body["token"].startswith("zmpat_")
    assert _mcp(api, body["token"]) == 200
    [listed] = [t for t in api.get("/owner/tokens").json() if t["id"] == body["id"]]
    assert "token" not in listed and listed["last_used_at"] is not None
    stored = asyncio.run(
        sql("select token_hash from platform.owner_tokens where id = :id", id=body["id"])
    )
    assert stored[0]["token_hash"] != body["token"]


@pytest.mark.integration
def test_a_revoked_token_is_401_on_mcp_and_leaves_the_list(api: TestClient) -> None:
    body = api.post("/owner/tokens", json={"name": "Desktop"}).json()
    assert api.delete(f"/owner/tokens/{body['id']}").status_code == 204
    assert _mcp(api, body["token"]) == 401
    assert body["id"] not in {t["id"] for t in api.get("/owner/tokens").json()}
    assert api.delete(f"/owner/tokens/{body['id']}").status_code == 404


@pytest.mark.integration
def test_an_owner_cant_see_or_revoke_another_owners_token(api: TestClient) -> None:
    async def other() -> uuid.UUID:
        registry = PlatformRegistry()
        try:
            return await create_owner(registry, f"other+{RUN}@zm.demo", "Other", "x" * 16)
        finally:
            await registry.aclose()

    other_id = asyncio.run(other())
    try:
        theirs = {"Authorization": f"Bearer {token('owner', client=None, sub=str(other_id))}"}
        body = api.post("/owner/tokens", json={"name": "Theirs"}, headers=theirs).json()
        assert body["id"] not in {t["id"] for t in api.get("/owner/tokens").json()}
        assert api.delete(f"/owner/tokens/{body['id']}").status_code == 404
        assert _mcp(api, body["token"]) == 200  # still theirs, still live
    finally:
        asyncio.run(sql("delete from platform.owners where id = :id", id=other_id))


@pytest.mark.integration
def test_a_name_is_required(api: TestClient) -> None:
    assert api.post("/owner/tokens", json={"name": "   "}).status_code == 422


@pytest.mark.integration
def test_an_owner_holds_at_most_20_live_tokens(api: TestClient) -> None:
    live = len(api.get("/owner/tokens").json())
    for i in range(20 - live):
        assert api.post("/owner/tokens", json={"name": f"t{i}"}).status_code == 201
    full = api.post("/owner/tokens", json={"name": "one too many"})
    assert full.status_code == 409 and "revoke one" in full.json()["detail"]
    first = api.get("/owner/tokens").json()[0]
    assert api.delete(f"/owner/tokens/{first['id']}").status_code == 204
    assert api.post("/owner/tokens", json={"name": "after a revoke"}).status_code == 201
