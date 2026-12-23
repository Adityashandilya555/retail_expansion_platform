"""MCP sign-in with OAuth 2.1 (S3-06): the claude.ai / ChatGPT connector flow, in process.

Unit tests run the whole flow over the ASGI app (discovery, registration, the owner's consent on
the console's API, the PKCE code exchange, `/mcp`, refresh, revocation) on an in-memory store;
the `integration` ones run the same flow on the platform database from scripts/dev-up.sh.
"""

import base64
import hashlib
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from zm_api import mcp_endpoint, mcp_oauth, settings
from zm_api.agent import tools
from zm_api.errors import ServiceUnavailable
from zm_api.main import create_app
from zm_api.mcp_oauth import AssistantOut, OAuthClient, Taken
from zm_api.owner_tokens import TokenOwner

from .conftest import JWT_SECRET
from .test_owner_clients import owner as platform_owner  # noqa: F401 (the migrated platform)

pytestmark = pytest.mark.anyio
ISSUER = "https://api.example.test"
CONSOLE = "https://console.example.test"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
CLIENT = str(uuid.uuid4())
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def owner_jwt(owner: uuid.UUID) -> dict[str, str]:
    claims = {"sub": str(owner), "kind": "owner", "exp": int(datetime.now(UTC).timestamp()) + 600}
    return {"Authorization": f"Bearer {jwt.encode(claims, JWT_SECRET, algorithm='HS256')}"}


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@dataclass
class Row:
    grant_id: uuid.UUID
    kind: str
    redirect_uri: str | None = None
    challenge: str | None = None
    expired: bool = False
    used: bool = False


@dataclass
class FakeStore:
    """The SqlStore's behaviour in memory; `active` owners only may approve or be acted for."""

    active: set[uuid.UUID] = field(default_factory=set)
    clients: dict[uuid.UUID, OAuthClient] = field(default_factory=dict)
    grants: dict[uuid.UUID, dict[str, Any]] = field(default_factory=dict)
    tokens: dict[str, Row] = field(default_factory=dict)

    async def register(self, name: str, redirect_uris: list[str]) -> uuid.UUID:
        cid = uuid.uuid4()
        self.clients[cid] = OAuthClient(cid, name, tuple(redirect_uris))
        return cid

    async def client(self, client_id: uuid.UUID) -> OAuthClient | None:
        return self.clients.get(client_id)

    async def approve(self, client_id, owner_id, code_hash, redirect_uri, challenge) -> bool:
        if owner_id not in self.active:
            return False
        live = [
            g
            for g, v in self.grants.items()
            if v["client"] == client_id and v["owner"] == owner_id and not v["revoked"]
        ]
        gid = live[0] if live else uuid.uuid4()
        self.grants.setdefault(gid, {"client": client_id, "owner": owner_id, "revoked": False})
        self.tokens[code_hash] = Row(gid, "code", redirect_uri, challenge)
        return True

    def _live(self, gid: uuid.UUID) -> bool:
        g = self.grants[gid]
        return not g["revoked"] and g["owner"] in self.active

    async def take(self, token_hash: str, kind: str) -> Taken | None:
        row = self.tokens.get(token_hash)
        if row is None or row.kind != kind:
            return None
        g = self.grants[row.grant_id]
        found = Taken(
            row.grant_id,
            g["client"],
            row.redirect_uri,
            row.challenge,
            row.expired,
            row.used,
            self._live(row.grant_id),
        )
        row.used = True
        return found

    async def issue(self, grant_id, access_hash, refresh_hash) -> None:
        self.tokens[access_hash] = Row(grant_id, "access")
        self.tokens[refresh_hash] = Row(grant_id, "refresh")

    async def find(self, token_hash: str) -> tuple[uuid.UUID, uuid.UUID] | None:
        row = self.tokens.get(token_hash)
        if row is None or row.kind == "code":
            return None
        return row.grant_id, self.grants[row.grant_id]["client"]

    async def revoke(self, grant_id: uuid.UUID) -> None:
        self.grants[grant_id]["revoked"] = True

    async def verify(self, access_hash: str) -> TokenOwner | None:
        row = self.tokens.get(access_hash)
        if row is None or row.kind != "access" or row.expired or not self._live(row.grant_id):
            return None
        g = self.grants[row.grant_id]
        name = self.clients[g["client"]].name
        may = g.get("may", False)
        return TokenOwner(g["owner"], "adi@example.com", row.grant_id, name, may)

    async def let_create(self, owner_id, grant_id, may) -> bool:
        g = self.grants.get(grant_id)
        if g is None or g["owner"] != owner_id or g["revoked"]:
            return False
        g["may"] = may
        return True

    async def assistants(self, owner_id: uuid.UUID) -> list[AssistantOut]:
        now = datetime.now(UTC)
        return [
            AssistantOut(
                id=gid,
                name=self.clients[g["client"]].name,
                redirect_hosts=mcp_oauth._hosts(self.clients[g["client"]].redirect_uris),
                created_at=now,
                last_used_at=None,
                may_create_clients=g.get("may", False),
            )
            for gid, g in self.grants.items()
            if g["owner"] == owner_id and not g["revoked"]
        ]

    async def revoke_for_owner(self, owner_id, grant_id) -> bool:
        g = self.grants.get(grant_id)
        if g is None or g["owner"] != owner_id or g["revoked"]:
            return False
        g["revoked"] = True
        return True


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_OAUTH_ISSUER", ISSUER + "/")
    monkeypatch.setenv("CONSOLE_BASE_URL", CONSOLE)


@pytest.fixture
def app(on: None, monkeypatch: pytest.MonkeyPatch) -> Any:
    calls: list[tuple] = []

    async def client_context(_request: Any, client_id: Any) -> Any:
        if client_id != CLIENT:
            raise ServiceUnavailable("This workspace isn't available yet")
        return "ctx"

    async def call(ctx: Any, author: Any, name: str, args: Any, **kw: Any) -> dict:
        calls.append((ctx, author, name, args, kw))
        return {"ok": True, "summary": "faked"}

    monkeypatch.setattr(mcp_endpoint, "client_context", client_context)
    monkeypatch.setattr(tools, "call", call)
    app = create_app()
    app.state.oauth = FakeStore()
    app.state.calls = calls
    return app


@asynccontextmanager
async def http(app: Any) -> AsyncIterator[httpx2.AsyncClient]:
    transport = httpx2.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=transport, base_url=ISSUER) as client:
            yield client


async def register(api: httpx2.AsyncClient, **body: Any) -> str:
    made = await api.post(
        "/oauth/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT], **body}
    )
    assert made.status_code == 201, made.text
    return made.json()["client_id"]


def params(client_id: str, challenge: str, **extra: str) -> dict[str, str]:
    return {
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "st-1",
        "scope": "mcp",
        "resource": f"{ISSUER}/mcp",
        **extra,
    }


async def approve(api: httpx2.AsyncClient, owner: uuid.UUID, query: dict[str, str]) -> str:
    """The console's part: the owner approves; the code from where it sends the browser."""
    decided = await api.post(
        "/owner/oauth/authorize", json={**query, "approve": True}, headers=owner_jwt(owner)
    )
    assert decided.status_code == 200, decided.text
    back = urlsplit(decided.json()["redirect_to"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    sent = parse_qs(back.query)
    assert sent["state"] == ["st-1"] and sent["iss"] == [ISSUER]
    return sent["code"][0]


async def exchange(api: httpx2.AsyncClient, client_id: str, code: str, verifier: str) -> Any:
    return await api.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": f"{ISSUER}/mcp",
        },
    )


async def signed_in(app: Any, api: httpx2.AsyncClient, owner: uuid.UUID) -> tuple[str, dict]:
    app.state.oauth.active.add(owner)
    client_id = await register(api)
    verifier, challenge = pkce()
    code = await approve(api, owner, params(client_id, challenge))
    got = await exchange(api, client_id, code, verifier)
    assert got.status_code == 200, got.text
    return client_id, got.json()


@asynccontextmanager
async def mcp_session(app: Any, access: str) -> AsyncIterator[Client]:
    headers = {"Authorization": f"Bearer {access}"}
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url=ISSUER, headers=headers) as h:
        async with Client(streamable_http_client(f"{ISSUER}/mcp", http_client=h)) as client:
            yield client


# --- acceptance: connect, approve, list tools, call get_overview; revoke → 401 -------------------


async def test_a_connector_signs_in_lists_the_tools_and_runs_get_overview(app) -> None:
    owner = uuid.uuid4()
    async with http(app) as api:
        # discovery, as the MCP spec has a client do it: the 401 names the metadata
        first = await api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert first.status_code == 401
        assert first.headers["www-authenticate"] == (
            f'Bearer resource_metadata="{ISSUER}/.well-known/oauth-protected-resource/mcp",'
            ' scope="mcp"'
        )
        prm = (await api.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert prm["resource"] == f"{ISSUER}/mcp" and prm["authorization_servers"] == [ISSUER]
        asm = (await api.get("/.well-known/oauth-authorization-server")).json()
        assert asm["issuer"] == ISSUER
        assert asm["code_challenge_methods_supported"] == ["S256"]
        assert asm["registration_endpoint"] == f"{ISSUER}/oauth/register"
        assert asm["authorization_response_iss_parameter_supported"] is True

        client_id, tokens_ = await signed_in(app, api, owner)
        assert tokens_["token_type"] == "Bearer" and tokens_["expires_in"] == 3600
        assert tokens_["access_token"].startswith("zmoat_")

        async with mcp_session(app, tokens_["access_token"]) as session:
            listed = {t.name for t in (await session.list_tools()).tools}
            result = await session.call_tool("get_overview", {"client_id": CLIENT})
        assert {"list_clients", "get_overview"} <= listed
        assert not result.is_error
        ctx, author, name, _args, kw = app.state.calls[0]
        assert (ctx, author, name, kw) == ("ctx", owner, "get_overview", {"via": "mcp"})


async def test_a_revoked_grant_is_401_on_the_next_call_and_leaves_the_list(app) -> None:
    owner = uuid.uuid4()
    async with http(app) as api:
        client_id, got = await signed_in(app, api, owner)
        listed = (await api.get("/owner/assistants", headers=owner_jwt(owner))).json()
        assert [(a["name"], a["redirect_hosts"]) for a in listed] == [
            ("Claude", ["https://claude.ai"])
        ]
        other = await api.delete(
            f"/owner/assistants/{listed[0]['id']}", headers=owner_jwt(uuid.uuid4())
        )
        assert other.status_code == 404  # another owner's
        gone = await api.delete(f"/owner/assistants/{listed[0]['id']}", headers=owner_jwt(owner))
        assert gone.status_code == 204
        assert (await api.get("/owner/assistants", headers=owner_jwt(owner))).json() == []
        call = await api.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {got['access_token']}"},
        )
        assert call.status_code == 401
        assert 'error="invalid_token"' in call.headers["www-authenticate"]
        refreshed = await api.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": got["refresh_token"],
                "client_id": client_id,
            },
        )
        assert refreshed.status_code == 400 and refreshed.json()["error"] == "invalid_grant"
    assert app.state.calls == []


# --- the code: PKCE S256, exact redirect, single use, one client --------------------------------


async def test_a_code_is_single_use_and_a_replay_revokes_the_grant(app) -> None:
    owner = uuid.uuid4()
    app.state.oauth.active.add(owner)
    async with http(app) as api:
        client_id = await register(api)
        verifier, challenge = pkce()
        code = await approve(api, owner, params(client_id, challenge))
        first = await exchange(api, client_id, code, verifier)
        again = await exchange(api, client_id, code, verifier)
        assert first.status_code == 200
        assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
        assert again.headers["cache-control"] == "no-store"
        call = await api.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {first.json()['access_token']}"},
        )
        assert call.status_code == 401  # the first exchange's tokens died with the grant


@pytest.mark.parametrize(
    "change",
    [
        {"code_verifier": "x" * 43},  # wrong verifier
        {"redirect_uri": REDIRECT + "/other"},  # not the authorization's redirect
        {"client_id": str(uuid.uuid4())},  # another client
        {"code_verifier": "short"},  # not a verifier at all
        {"resource": "https://evil.example/mcp"},
        {"grant_type": "password"},
        {"client_id": "nope"},
        {"code": ""},
    ],
)
async def test_an_exchange_that_doesnt_match_the_authorization_is_refused(app, change) -> None:
    owner = uuid.uuid4()
    app.state.oauth.active.add(owner)
    async with http(app) as api:
        client_id = await register(api)
        verifier, challenge = pkce()
        code = await approve(api, owner, params(client_id, challenge))
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            **change,
        }
        got = await api.post("/oauth/token", data=form)
    assert got.status_code in {400, 401}
    assert got.json()["error"] in {
        "invalid_grant",
        "invalid_request",
        "invalid_target",
        "unsupported_grant_type",
        "invalid_client",
    }
    assert "access_token" not in got.json()


async def test_an_expired_code_is_refused(app) -> None:
    owner = uuid.uuid4()
    app.state.oauth.active.add(owner)
    async with http(app) as api:
        client_id = await register(api)
        verifier, challenge = pkce()
        code = await approve(api, owner, params(client_id, challenge))
        for row in app.state.oauth.tokens.values():
            row.expired = True
        got = await exchange(api, client_id, code, verifier)
    assert got.json()["error"] == "invalid_grant"


async def test_a_body_that_isnt_a_form_or_repeats_a_key_is_refused(app) -> None:
    async with http(app) as api:
        as_json = await api.post("/oauth/token", json={"grant_type": "authorization_code"})
        doubled = await api.post(
            "/oauth/token", content="grant_type=refresh_token&grant_type=x", headers=FORM
        )
    assert as_json.json()["error"] == doubled.json()["error"] == "invalid_request"


# --- refresh: rotation and reuse detection -------------------------------------------------------


async def test_a_refresh_token_rotates_and_a_reused_one_revokes_the_grant(app) -> None:
    owner = uuid.uuid4()
    async with http(app) as api:
        client_id, got = await signed_in(app, api, owner)
        form = {"grant_type": "refresh_token", "client_id": client_id}
        rotated = await api.post(
            "/oauth/token", data={**form, "refresh_token": got["refresh_token"]}
        )
        assert rotated.status_code == 200
        new = rotated.json()
        assert new["refresh_token"] != got["refresh_token"]
        wrong = await api.post(
            "/oauth/token",
            data={**form, "client_id": str(uuid.uuid4()), "refresh_token": new["refresh_token"]},
        )
        assert (
            wrong.json()["error"] == "invalid_grant"
        )  # another client can't use it (and burns it)
        replay = await api.post(
            "/oauth/token", data={**form, "refresh_token": got["refresh_token"]}
        )
        assert replay.json()["error"] == "invalid_grant"
        assert await app.state.oauth.verify(mcp_oauth._sha(new["access_token"])) is None
        missing = await api.post("/oauth/token", data=form)
        assert missing.json()["error"] == "invalid_request"


# --- authorize: never redirect to an unregistered URI; S256 only ---------------------------------


async def test_authorize_sends_the_browser_to_the_consoles_consent_page(app) -> None:
    async with http(app) as api:
        client_id = await register(api)
        _, challenge = pkce()
        got = await api.get("/oauth/authorize", params=params(client_id, challenge))
    assert got.status_code == 302
    where = urlsplit(got.headers["location"])
    assert f"{where.scheme}://{where.netloc}{where.path}" == f"{CONSOLE}/assistants/authorize"
    assert parse_qs(where.query)["client_id"] == [client_id]


@pytest.mark.parametrize(
    "change",
    [
        {"redirect_uri": "https://evil.example/cb"},
        {"redirect_uri": REDIRECT + "?x=1"},
        {"client_id": "x"},
    ],
)
async def test_a_wrong_client_or_redirect_is_an_error_page_never_a_redirect(app, change) -> None:
    async with http(app) as api:
        client_id = await register(api)
        _, challenge = pkce()
        got = await api.get("/oauth/authorize", params={**params(client_id, challenge), **change})
    assert got.status_code == 400 and "location" not in got.headers


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": ""}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"resource": "https://other.example/mcp"}, "invalid_target"),
    ],
)
async def test_a_bad_request_goes_back_to_the_assistant_with_its_error(app, change, error) -> None:
    async with http(app) as api:
        client_id = await register(api)
        _, challenge = pkce()
        got = await api.get("/oauth/authorize", params={**params(client_id, challenge), **change})
    assert got.status_code == 302
    sent = parse_qs(urlsplit(got.headers["location"]).query)
    assert sent["error"] == [error] and sent["state"] == ["st-1"] and sent["iss"] == [ISSUER]


async def test_authorize_needs_the_consoles_address(app, monkeypatch) -> None:
    monkeypatch.delenv("CONSOLE_BASE_URL")
    async with http(app) as api:
        client_id = await register(api)
        query = params(client_id, pkce()[1])
        query.pop("redirect_uri")  # one registered: it is the default
        got = await api.get("/oauth/authorize", params=query)
    assert got.status_code == 503


# --- consent on the console ----------------------------------------------------------------------


async def test_the_console_shows_who_asks_and_a_denial_goes_back_as_access_denied(app) -> None:
    owner = uuid.uuid4()
    async with http(app) as api:
        client_id = await register(api, client_name="  ChatGPT  ")
        query = params(client_id, pkce()[1])
        asked = await api.get("/owner/oauth/request", params=query, headers=owner_jwt(owner))
        assert asked.json() == {"client_name": "ChatGPT", "redirect_host": "https://claude.ai"}
        denied = await api.post(
            "/owner/oauth/authorize", json={**query, "approve": False}, headers=owner_jwt(owner)
        )
        sent = parse_qs(urlsplit(denied.json()["redirect_to"]).query)
        assert sent["error"] == ["access_denied"] and "code" not in sent
        bad = await api.get(
            "/owner/oauth/request",
            params={**query, "code_challenge_method": "plain"},
            headers=owner_jwt(owner),
        )
        assert bad.status_code == 400
        anonymous = await api.get("/owner/oauth/request", params=query)
        assert anonymous.status_code == 401


async def test_an_owner_who_isnt_active_cant_approve(app) -> None:
    async with http(app) as api:
        client_id = await register(api)
        query = params(client_id, pkce()[1])
        got = await api.post(
            "/owner/oauth/authorize",
            json={**query, "approve": True},
            headers=owner_jwt(uuid.uuid4()),
        )
    assert got.status_code == 401


# --- registration --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"redirect_uris": ["http://evil.example/cb"]},  # http off loopback
        {"redirect_uris": ["https://claude.ai/cb#frag"]},
        {"redirect_uris": []},
        {"redirect_uris": "https://claude.ai/cb"},
        {"redirect_uris": ["https://claude.ai/cb"], "grant_types": ["client_credentials"]},
        {"redirect_uris": ["https://claude.ai/cb"], "response_types": ["token"]},
        {"redirect_uris": ["https://" + "a" * 2001]},
        {"redirect_uris": [5]},
        ["not", "an", "object"],
        # review of PR 301: a browser and urlsplit must agree on the host the consent page shows
        {"redirect_uris": ["https://evil.example\\@claude.ai/cb"]},
        {"redirect_uris": ["https://claude.ai@evil.example/cb"]},
        {"redirect_uris": ["https://evil.example%5C@claude.ai/cb"]},
        {"redirect_uris": ["https://claude.ai/c b"]},
        {"redirect_uris": ["https://claud\u00e9.ai/cb"]},
        {"redirect_uris": ["https://claude.ai:x/cb"]},
    ],
)
async def test_a_registration_outside_the_rules_is_refused(app, body) -> None:
    async with http(app) as api:
        got = await api.post("/oauth/register", json=body)
    assert got.status_code == 400
    assert got.json()["error"] in {"invalid_redirect_uri", "invalid_client_metadata"}


async def test_a_registration_is_a_public_client_and_loopback_is_allowed(app) -> None:
    async with http(app) as api:
        got = await api.post(
            "/oauth/register",
            json={
                "redirect_uris": ["http://127.0.0.1:33418/callback"],
                "token_endpoint_auth_method": "client_secret_post",
            },
        )
        junk = await api.post(
            "/oauth/register", content=b"{", headers={"Content-Type": "application/json"}
        )
        huge = await api.post("/oauth/register", content=b"x" * 20_000)
    body = got.json()
    assert got.status_code == 201 and body["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in body and body["client_name"] == "Unnamed assistant"
    assert junk.status_code == huge.status_code == 400


async def test_an_address_past_its_rate_gets_429(app) -> None:
    app.state.oauth_limit = mcp_oauth.RateLimit(1, 60.0)
    async with http(app) as api:
        await register(api)
        assert (await api.post("/oauth/register", json={})).status_code == 429
        assert (await api.post("/oauth/token", data={})).status_code == 429
        assert (await api.post("/oauth/revoke", data={})).status_code == 429


# --- revocation (RFC 7009) -----------------------------------------------------------------------


async def test_revoking_a_token_signs_its_assistant_out_only_for_its_own_client(app) -> None:
    owner = uuid.uuid4()
    async with http(app) as api:
        client_id, got = await signed_in(app, api, owner)
        access = mcp_oauth._sha(got["access_token"])
        other = await api.post(
            "/oauth/revoke", data={"token": got["refresh_token"], "client_id": str(uuid.uuid4())}
        )
        assert other.status_code == 200
        assert await app.state.oauth.verify(access) is not None  # another client can't
        unknown = await api.post(
            "/oauth/revoke", data={"token": "zmort_nope", "client_id": client_id}
        )
        assert unknown.status_code == 200
        mine = await api.post(
            "/oauth/revoke", data={"token": got["refresh_token"], "client_id": client_id}
        )
        assert mine.status_code == 200
        assert await app.state.oauth.verify(access) is None
        empty = await api.post("/oauth/revoke", data={"client_id": client_id})
        assert empty.json()["error"] == "invalid_request"


# --- off while MCP_OAUTH_ISSUER is unset ---------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/.well-known/oauth-protected-resource"),
        ("get", "/.well-known/oauth-protected-resource/mcp"),
        ("get", "/.well-known/oauth-authorization-server"),
        ("post", "/oauth/register"),
        ("post", "/oauth/token"),
        ("post", "/oauth/revoke"),
        ("get", "/oauth/authorize?client_id=x"),
    ],
)
async def test_everything_is_404_while_the_issuer_isnt_set(method, path, monkeypatch) -> None:
    monkeypatch.delenv("MCP_OAUTH_ISSUER", raising=False)
    app = create_app()
    async with http(app) as api:
        assert (await api.request(method, path)).status_code == 404


async def test_an_access_token_is_nothing_while_the_issuer_isnt_set(monkeypatch) -> None:
    monkeypatch.delenv("MCP_OAUTH_ISSUER", raising=False)
    assert mcp_oauth.challenge("invalid_token") == "Bearer"
    assert await mcp_oauth.verify(None, "zmoat_anything") is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    [
        "http://api.example.com",
        "https://a.example?x=1",
        "ftp://x",
        "http://localhost.evil.com",  # not loopback: the host is compared exactly
        "https://",
        "https://a.example:port",
    ],
)
def test_the_issuer_must_be_https(value, monkeypatch) -> None:
    monkeypatch.setenv("MCP_OAUTH_ISSUER", value)
    with pytest.raises(RuntimeError):
        settings.mcp_oauth_issuer()


def test_a_local_issuer_may_be_http(monkeypatch) -> None:
    monkeypatch.setenv("MCP_OAUTH_ISSUER", "http://localhost:8000/")
    assert settings.mcp_oauth_issuer() == "http://localhost:8000"


def test_resource_indicators_match_this_servers_mcp_only() -> None:
    assert mcp_oauth.resource_ok(ISSUER, "HTTPS://API.example.test/mcp/")
    assert mcp_oauth.resource_ok(ISSUER, ISSUER)
    assert not mcp_oauth.resource_ok(ISSUER, f"{ISSUER}/mcp?x=1")
    assert not mcp_oauth.resource_ok(ISSUER, f"{ISSUER}/other")


def test_a_redirect_uri_that_cant_be_parsed_is_refused() -> None:
    assert not mcp_oauth.redirect_ok("https://[::1")
    assert mcp_oauth.redirect_ok("http://localhost:1234/cb")


def test_s256_is_rfc_7636s_example() -> None:
    # RFC 7636 appendix B
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # NOSONAR: a published test vector
    assert mcp_oauth.s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"  # NOSONAR


# --- integration: the platform database ----------------------------------------------------------


@pytest.fixture
def real(platform_owner: str, on: None) -> tuple[Any, uuid.UUID]:  # noqa: F811
    """The app on the migrated platform database, and the owner made there."""
    app = create_app()
    return app, uuid.UUID(jwt.decode(platform_owner, JWT_SECRET, algorithms=["HS256"])["sub"])


async def _assistants(api: httpx2.AsyncClient, owner: uuid.UUID) -> list[dict]:
    return (await api.get("/owner/assistants", headers=owner_jwt(owner))).json()


@pytest.mark.integration
async def test_the_flow_on_the_platform_database(real) -> None:
    app, owner = real
    oauth = app.state.oauth
    async with http(app) as api:
        client_id = await register(api)
        verifier, challenge = pkce()
        code = await approve(api, owner, params(client_id, challenge))
        assert (await exchange(api, client_id, code, "y" * 43)).json()["error"] == "invalid_grant"
        # that attempt used the code up, and a second use revokes the grant
        assert (await exchange(api, client_id, code, verifier)).json()["error"] == "invalid_grant"
        assert await _assistants(api, owner) == []

        code = await approve(api, owner, params(client_id, challenge))  # a new grant
        got = (await exchange(api, client_id, code, verifier)).json()
        assert (await oauth.verify(mcp_oauth._sha(got["access_token"]))).owner_id == owner
        form = {"grant_type": "refresh_token", "client_id": client_id}
        new = (
            await api.post("/oauth/token", data={**form, "refresh_token": got["refresh_token"]})
        ).json()
        assert new["access_token"] != got["access_token"]
        listed = await _assistants(api, owner)
        assert [(a["name"], a["redirect_hosts"]) for a in listed] == [
            ("Claude", ["https://claude.ai"])
        ]
        assert listed[0]["last_used_at"] is not None  # the verify above

        # #559: the right to create clients is off, and the console's to give
        right = f"/owner/assistants/{listed[0]['id']}"
        may = {"may_create_clients": True}
        assert listed[0]["may_create_clients"] is False
        stranger = await api.patch(right, json=may, headers=owner_jwt(uuid.uuid4()))
        assert stranger.status_code == 404
        assert (await api.patch(right, json=may, headers=owner_jwt(owner))).status_code == 204
        signed = await oauth.verify(mcp_oauth._sha(new["access_token"]))
        assert (signed.name, signed.may_create_clients) == ("Claude", True)

        await approve(api, owner, params(client_id, challenge))  # the same grant, kept
        assert len(await _assistants(api, owner)) == 1

        revoked = {"token": new["access_token"], "client_id": client_id}
        assert (await api.post("/oauth/revoke", data=revoked)).status_code == 200
        assert await oauth.verify(mcp_oauth._sha(new["access_token"])) is None
        refused = await api.post(
            "/oauth/token", data={**form, "refresh_token": new["refresh_token"]}
        )
        assert refused.json()["error"] == "invalid_grant"

        code = await approve(api, owner, params(client_id, challenge))
        got = (await exchange(api, client_id, code, verifier)).json()
        [again] = await _assistants(api, owner)
        assert again["may_create_clients"] is False  # a new sign-in starts without it
        grant = again["id"]
        gone = await api.delete(f"/owner/assistants/{grant}", headers=owner_jwt(owner))
        assert gone.status_code == 204
        call = await api.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {got['access_token']}"},
        )
        assert call.status_code == 401
    assert await oauth.client(uuid.uuid4()) is None
    assert await oauth.find("nope") is None
    assert not await oauth.approve(uuid.UUID(client_id), uuid.uuid4(), "h", REDIRECT, challenge)


@pytest.mark.integration
async def test_a_client_nobody_approved_within_a_day_is_dropped_at_the_next_registration(
    real,
) -> None:
    """Review of PR 301: open registration can't grow the table without limit; a client with a
    grant stays, however old."""
    from sqlalchemy import text

    app, owner = real
    async with http(app) as api:
        stale = uuid.UUID(await register(api))
        kept = uuid.UUID(await register(api))
        verifier, challenge = pkce()
        await approve(api, owner, params(str(kept), challenge))
        async with app.state.platform.engine().begin() as conn:
            await conn.execute(
                text(
                    "update platform.mcp_oauth_clients set created_at = now() - interval '2 days'"
                    " where id = any(:ids)"
                ),
                {"ids": [stale, kept]},
            )
        await register(api)
    oauth = app.state.oauth
    assert await oauth.client(stale) is None
    assert await oauth.client(kept) is not None
