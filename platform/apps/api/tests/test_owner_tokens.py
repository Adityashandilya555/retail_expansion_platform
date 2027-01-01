"""`/owner/tokens` (#181): an owner's personal access tokens for `/mcp`.

Unit: who may call it. `integration`: the platform database from scripts/dev-up.sh (pg-platform
only).
"""

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from zm_api import cli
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
    ids=["list", "create", "revoke"],  # same on every run, so parallel workers agree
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


def _other_owner(email: str) -> uuid.UUID:
    async def make() -> uuid.UUID:
        registry = PlatformRegistry()
        try:
            return await create_owner(registry, email, "Other", "x" * 16)
        finally:
            await registry.aclose()

    return asyncio.run(make())


@pytest.mark.integration
def test_an_owner_cant_see_or_revoke_another_owners_token(api: TestClient) -> None:
    other_id = _other_owner(f"other+{RUN}@zm.demo")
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
    try:
        live = len(api.get("/owner/tokens").json())
        for i in range(20 - live):
            assert api.post("/owner/tokens", json={"name": f"t{i}"}).status_code == 201
        full = api.post("/owner/tokens", json={"name": "one too many"})
        assert full.status_code == 409 and "revoke one" in full.json()["detail"]
        first = api.get("/owner/tokens").json()[0]
        assert api.delete(f"/owner/tokens/{first['id']}").status_code == 204
        assert api.post("/owner/tokens", json={"name": "after a revoke"}).status_code == 201
    finally:  # the module's owner, empty again for any test after this one
        for t in api.get("/owner/tokens").json():
            api.delete(f"/owner/tokens/{t['id']}")


@pytest.mark.integration
def test_a_suspended_owner_loses_the_console_at_once(
    api: TestClient, real_owner_check: None
) -> None:
    """Issue 679, on the real table: active, suspended, active again, then removed."""
    other_id = _other_owner(f"at-once+{RUN}@zm.demo")
    theirs = {"Authorization": f"Bearer {token('owner', client=None, sub=str(other_id))}"}

    def after(change: str | None) -> int:
        if change:
            asyncio.run(sql(f"{change} where id = :id", id=other_id))
        return api.get("/owner/templates", headers=theirs).status_code

    try:
        assert after(None) == 200
        assert after("update platform.owners set status = 'suspended'") == 401
        assert after("update platform.owners set status = 'active'") == 200
    finally:
        assert after("delete from platform.owners") == 401


@pytest.mark.integration
def test_a_suspended_owner_mints_nothing_and_their_tokens_can_still_be_revoked(
    api: TestClient,
) -> None:
    email = f"suspended+{RUN}@zm.demo"
    other_id = _other_owner(email)
    theirs = {"Authorization": f"Bearer {token('owner', client=None, sub=str(other_id))}"}
    try:
        body = api.post("/owner/tokens", json={"name": "Laptop"}, headers=theirs).json()
        asyncio.run(
            sql("update platform.owners set status = 'suspended' where id = :id", id=other_id)
        )
        # their sign-in outlives the suspension by up to 15 minutes: it mints nothing more
        assert api.post("/owner/tokens", json={"name": "more"}, headers=theirs).status_code == 401
        assert cli.main(["owners", "token", "--email", email, "--revoke", body["id"]]) == 0
        [row] = asyncio.run(
            sql("select revoked_at from platform.owner_tokens where id = :id", id=body["id"])
        )
        assert row["revoked_at"] is not None  # so reactivating them doesn't bring it back
    finally:
        asyncio.run(sql("delete from platform.owners where id = :id", id=other_id))
    gone = api.post("/owner/tokens", json={"name": "gone"}, headers=theirs)
    assert gone.status_code == 401  # a deleted owner: 401, not a foreign-key 500
