"""OAuth 2.1 sign-in for `/mcp` (S3-06): claude.ai and ChatGPT connectors.

The API is both the resource server (`/mcp`) and its authorization server, following the MCP
authorization spec (2026-07-28): protected-resource metadata (RFC 9728), authorization-server
metadata (RFC 8414), dynamic client registration (RFC 7591; public clients only), the
authorization code grant with PKCE (S256 only), rotating refresh tokens, revocation (RFC 7009) and
the `iss` response parameter (RFC 9207). On while `MCP_OAUTH_ISSUER` is set; otherwise every route
here is 404 and `/mcp` takes owner tokens only.

Consent is the owner's, on the console: `/oauth/authorize` checks the request and sends the browser
to the console's `/assistants/authorize`, where a signed-in owner approves or denies the named
assistant (`/owner/oauth/*`). An approval is a grant, listed and revocable on the AI assistants
page (`/owner/assistants`); revoking it ends its tokens at once.

Codes and tokens are random, opaque and stored as sha256 only. A code lives CODE_TTL seconds and
is used once; a refresh token is used once and replaced. A second use of either revokes the grant
(a stolen copy is in play). Which assistant a token is for comes only from the token's own row.
Nothing here logs a code, token or verifier.
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import text

from zm_api import settings
from zm_api.auth import RateLimit
from zm_api.context import OwnerCtx, PlatformRegistry, owner_router
from zm_api.errors import BadRequest, NotFound, ServiceUnavailable, TooManyRequests, Unauthorized
from zm_api.owner_tokens import MayCreateIn, TokenOwner

SCOPE = "mcp"
ACCESS_PREFIX = "zmoat_"
REFRESH_PREFIX = "zmort_"
CODE_TTL = 60
"""Seconds a code may wait to be exchanged: consent is already given when it is made."""
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
MAX_REDIRECT_URIS = 10
MAX_URI = 2000
MAX_BODY = 16_384
RATE_IP = (30, 60.0)
"""Registrations, token and revocation requests an address may send per that many seconds."""
_PKCE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_log = logging.getLogger("zm_api.mcp_oauth")


def issuer() -> str:
    found = settings.mcp_oauth_issuer()
    if found is None:
        raise NotFound()
    return found


def resource(base: str) -> str:
    """The canonical URI of `/mcp` (RFC 8707), what tokens here are for."""
    return f"{base}/mcp"


def metadata_url(base: str) -> str:
    return f"{base}/.well-known/oauth-protected-resource/mcp"


def challenge(error: str | None = None) -> str:
    """`/mcp`'s WWW-Authenticate: where to sign in (RFC 9728 section 5.1), once it is on."""
    base = settings.mcp_oauth_issuer()
    if base is None:
        return "Bearer"
    found = f'Bearer resource_metadata="{metadata_url(base)}", scope="{SCOPE}"'
    return found + (f', error="{error}"' if error else "")


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


# --- storage -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OAuthClient:
    id: UUID
    name: str
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True)
class Taken:
    """A code or refresh token as it was before this use marked it used."""

    grant_id: UUID
    client_id: UUID
    redirect_uri: str | None
    code_challenge: str | None
    expired: bool
    reused: bool
    live: bool
    """Its grant isn't revoked and its owner is active."""


class AssistantOut(BaseModel):
    """An assistant an owner approved (S3-06): it reaches `/mcp` until revoked."""

    id: UUID
    name: str
    """The name it registered with, e.g. "Claude"."""
    redirect_hosts: list[str]
    """Where its sign-ins return to, e.g. `claude.ai`."""
    created_at: datetime
    last_used_at: datetime | None
    may_create_clients: bool = False
    """It may create a client without asking (issue 559); off until the owner turns it on."""


class Store(Protocol):
    async def register(self, name: str, redirect_uris: list[str]) -> UUID: ...
    async def client(self, client_id: UUID) -> OAuthClient | None: ...
    async def approve(
        self, client_id: UUID, owner_id: UUID, code_hash: str, redirect_uri: str, challenge: str
    ) -> bool: ...
    async def take(self, token_hash: str, kind: str) -> Taken | None: ...
    async def issue(self, grant_id: UUID, access_hash: str, refresh_hash: str) -> None: ...
    async def find(self, token_hash: str) -> tuple[UUID, UUID] | None: ...
    async def revoke(self, grant_id: UUID) -> None: ...
    async def verify(self, access_hash: str) -> TokenOwner | None: ...
    async def assistants(self, owner_id: UUID) -> list[AssistantOut]: ...
    async def revoke_for_owner(self, owner_id: UUID, grant_id: UUID) -> bool: ...
    async def let_create(self, owner_id: UUID, grant_id: UUID, may: bool) -> bool: ...


_TOKENS = "platform.mcp_oauth_tokens"
_GRANTS = "platform.mcp_oauth_grants"


class SqlStore:
    """The `platform.mcp_oauth_*` tables (migration 0007)."""

    def __init__(self, platform: PlatformRegistry) -> None:
        self.platform = platform

    async def register(self, name: str, redirect_uris: list[str]) -> UUID:
        async with self.platform.engine().begin() as conn:
            # registration is open (DCR): a client nobody approved within a day is dropped, so
            # the table can't grow without limit
            await conn.execute(
                text(
                    "delete from platform.mcp_oauth_clients c where c.created_at <"
                    " now() - interval '1 day' and not exists (select 1 from"
                    f" {_GRANTS} g where g.client_id = c.id)"
                )
            )
            return (
                await conn.execute(
                    text(
                        "insert into platform.mcp_oauth_clients (name, redirect_uris)"
                        " values (:name, cast(:uris as text[])) returning id"
                    ),
                    {"name": name, "uris": redirect_uris},
                )
            ).scalar_one()

    async def client(self, client_id: UUID) -> OAuthClient | None:
        async with self.platform.engine().connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "select id, name, redirect_uris from platform.mcp_oauth_clients"
                        " where id = :id"
                    ),
                    {"id": client_id},
                )
            ).one_or_none()
        return None if row is None else OAuthClient(row[0], row[1], tuple(row[2]))

    async def approve(
        self, client_id: UUID, owner_id: UUID, code_hash: str, redirect_uri: str, challenge: str
    ) -> bool:
        """The owner's live grant for the client (made on first approval) and a code for it;
        False when the owner isn't active."""
        async with self.platform.engine().begin() as conn:
            grant = (
                await conn.execute(
                    text(
                        f"insert into {_GRANTS} (client_id, owner_id)"
                        " select :client, o.id from platform.owners o"
                        " where o.id = :owner and o.status = 'active'"
                        " on conflict (client_id, owner_id) where revoked_at is null"
                        " do update set approved_at = now() returning id"
                    ),
                    {"client": client_id, "owner": owner_id},
                )
            ).scalar_one_or_none()
            if grant is None:
                return False
            await conn.execute(
                text(
                    f"insert into {_TOKENS} (token_hash, grant_id, kind, redirect_uri,"
                    " code_challenge, expires_at) values (:hash, :grant, 'code', :uri,"
                    " :challenge, now() + make_interval(secs => :ttl))"
                ),
                {
                    "hash": code_hash,
                    "grant": grant,
                    "uri": redirect_uri,
                    "challenge": challenge,
                    "ttl": CODE_TTL,
                },
            )
        return True

    async def take(self, token_hash: str, kind: str) -> Taken | None:
        async with self.platform.engine().begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "select t.grant_id, g.client_id, t.redirect_uri, t.code_challenge,"
                        " t.expires_at <= now(), t.used_at is not null,"
                        " g.revoked_at is null and o.status = 'active'"
                        f" from {_TOKENS} t join {_GRANTS} g on g.id = t.grant_id"
                        " join platform.owners o on o.id = g.owner_id"
                        " where t.token_hash = :hash and t.kind = :kind for update of t"
                    ),
                    {"hash": token_hash, "kind": kind},
                )
            ).one_or_none()
            if row is None:
                return None
            await conn.execute(
                text(f"update {_TOKENS} set used_at = now() where token_hash = :hash"),
                {"hash": token_hash},
            )
        return Taken(*row)

    async def issue(self, grant_id: UUID, access_hash: str, refresh_hash: str) -> None:
        async with self.platform.engine().begin() as conn:
            for hash_, kind, ttl in (
                (access_hash, "access", ACCESS_TTL),
                (refresh_hash, "refresh", REFRESH_TTL),
            ):
                await conn.execute(
                    text(
                        f"insert into {_TOKENS} (token_hash, grant_id, kind, expires_at)"
                        " values (:hash, :grant, :kind, now() + make_interval(secs => :ttl))"
                    ),
                    {"hash": hash_, "grant": grant_id, "kind": kind, "ttl": ttl},
                )
            # what can no longer be used or caught being reused, a day on
            await conn.execute(
                text(f"delete from {_TOKENS} where expires_at < now() - interval '1 day'")
            )

    async def find(self, token_hash: str) -> tuple[UUID, UUID] | None:
        async with self.platform.engine().connect() as conn:
            row = (
                await conn.execute(
                    text(
                        f"select t.grant_id, g.client_id from {_TOKENS} t"
                        f" join {_GRANTS} g on g.id = t.grant_id"
                        " where t.token_hash = :hash and t.kind in ('access', 'refresh')"
                    ),
                    {"hash": token_hash},
                )
            ).one_or_none()
        return None if row is None else (row[0], row[1])

    async def revoke(self, grant_id: UUID) -> None:
        async with self.platform.engine().begin() as conn:
            await conn.execute(
                text(
                    f"update {_GRANTS} set revoked_at = now() where id = :id and revoked_at is null"
                ),
                {"id": grant_id},
            )

    async def verify(self, access_hash: str) -> TokenOwner | None:
        """The owner a live access token acts for; its grant's use is noted at most once a
        minute."""
        async with self.platform.engine().begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "select g.id, o.id, o.email::text, c.name, g.may_create_clients"
                        f" from {_TOKENS} t join {_GRANTS} g on g.id = t.grant_id"
                        " join platform.mcp_oauth_clients c on c.id = g.client_id"
                        " join platform.owners o on o.id = g.owner_id"
                        " where t.token_hash = :hash and t.kind = 'access'"
                        " and t.expires_at > now() and g.revoked_at is null"
                        " and o.status = 'active'"
                    ),
                    {"hash": access_hash},
                )
            ).one_or_none()
            if row is None:
                return None
            await conn.execute(
                text(
                    f"update {_GRANTS} set last_used_at = now() where id = :id and"
                    " (last_used_at is null or last_used_at < now() - interval '1 minute')"
                ),
                {"id": row[0]},
            )
        return TokenOwner(row[1], row[2], row[0], row[3], row[4])

    async def assistants(self, owner_id: UUID) -> list[AssistantOut]:
        async with self.platform.engine().connect() as conn:
            rows = await conn.execute(
                text(
                    "select g.id, c.name, c.redirect_uris, g.created_at, g.last_used_at,"
                    " g.may_create_clients"
                    f" from {_GRANTS} g join platform.mcp_oauth_clients c on c.id = g.client_id"
                    " where g.owner_id = :owner and g.revoked_at is null"
                    " order by g.created_at desc"
                ),
                {"owner": owner_id},
            )
            return [
                AssistantOut(
                    id=r[0],
                    name=r[1],
                    redirect_hosts=_hosts(r[2]),
                    created_at=r[3],
                    last_used_at=r[4],
                    may_create_clients=r[5],
                )
                for r in rows
            ]

    async def revoke_for_owner(self, owner_id: UUID, grant_id: UUID) -> bool:
        async with self.platform.engine().begin() as conn:
            found = await conn.execute(
                text(
                    f"update {_GRANTS} set revoked_at = now() where id = :id"
                    " and owner_id = :owner and revoked_at is null returning id"
                ),
                {"id": grant_id, "owner": owner_id},
            )
            return found.first() is not None

    async def let_create(self, owner_id: UUID, grant_id: UUID, may: bool) -> bool:
        async with self.platform.engine().begin() as conn:
            found = await conn.execute(
                text(
                    f"update {_GRANTS} set may_create_clients = :may where id = :id"
                    " and owner_id = :owner and revoked_at is null returning id"
                ),
                {"may": may, "id": grant_id, "owner": owner_id},
            )
            return found.first() is not None


def origin(uri: str) -> str:
    """`scheme://host[:port]` of a redirect URI: what the consent page and the assistants list
    show, so a look-alike on another scheme or port isn't hidden behind a bare host name."""
    parts = urlsplit(uri)
    return f"{parts.scheme}://{parts.netloc}"


def _hosts(uris: Any) -> list[str]:
    return sorted({origin(u) for u in uris})


def store(request: Request) -> Store:
    return request.app.state.oauth


async def verify(request: Request, raw: str) -> TokenOwner | None:
    """`/mcp`: the owner an OAuth access token acts for; None for anything else."""
    if settings.mcp_oauth_issuer() is None or not raw.startswith(ACCESS_PREFIX):
        return None
    return await store(request).verify(_sha(raw))


# --- metadata ------------------------------------------------------------------------------------

public = APIRouter(include_in_schema=False)


@public.get("/.well-known/oauth-protected-resource")
@public.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource() -> dict[str, Any]:
    base = issuer()
    return {
        "resource": resource(base),
        "authorization_servers": [base],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": "Z-Matrix",
    }


@public.get("/.well-known/oauth-authorization-server")
async def authorization_server() -> dict[str, Any]:
    base = issuer()
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [SCOPE],
        "authorization_response_iss_parameter_supported": True,
    }


# --- registration (RFC 7591) ---------------------------------------------------------------------


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    body = {"error": error, "error_description": description}
    headers = dict(_NO_STORE)
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(body, status_code=status, headers=headers)


def _limited(request: Request) -> bool:
    return not request.app.state.oauth_limit.allow(request.client.host if request.client else "-")


def redirect_ok(uri: Any) -> bool:
    """An absolute https URI, or http on a loopback host (native apps); no fragment. Only plain
    printable ASCII, no backslash and no userinfo, and it reads back as written: a browser and
    Python then agree on its host (`https://evil.example\\@claude.ai/cb` is evil.example to a
    browser and claude.ai to urlsplit)."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI:
        return False
    if any(not 0x21 <= ord(c) <= 0x7E for c in uri) or "\\" in uri:
        return False
    try:
        parts = urlsplit(uri)
        _ = parts.port  # a port that isn't a number raises here
    except ValueError:
        return False
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return False
    if urlunsplit(parts) != uri or "%5c" in parts.netloc.lower():
        return False
    if parts.fragment or "#" in uri or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}


def _registration(body: Any) -> tuple[str, list[str]] | str:
    """(name, redirect URIs) of a registration, or why it is refused."""
    if not isinstance(body, dict):
        return "Send the client's metadata as a JSON object"
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= MAX_REDIRECT_URIS:
        return f"redirect_uris: one to {MAX_REDIRECT_URIS} URIs"
    if not all(redirect_ok(u) for u in uris):
        return "redirect_uris: each must be https, or http on localhost, without a fragment"
    if not set(body.get("grant_types") or ["authorization_code"]) <= {
        "authorization_code",
        "refresh_token",
    }:
        return "grant_types: only authorization_code and refresh_token"
    if not set(body.get("response_types") or ["code"]) <= {"code"}:
        return "response_types: only code"
    name = body.get("client_name")
    name = name.strip()[:80] if isinstance(name, str) and name.strip() else "Unnamed assistant"
    return name, list(dict.fromkeys(uris))


@public.post("/oauth/register")
async def register(request: Request) -> Response:
    issuer()
    if _limited(request):
        raise TooManyRequests(retry_after=60)
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _oauth_error("invalid_client_metadata", "Too large")
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        body = None
    found = _registration(body)
    if isinstance(found, str):
        error = "invalid_redirect_uri" if "redirect" in found else "invalid_client_metadata"
        return _oauth_error(error, found)
    name, uris = found
    client_id = await store(request).register(name, uris)
    _log.info("mcp oauth client registered", extra={"oauth_client": str(client_id)})
    answer = {
        "client_id": str(client_id),
        "client_name": name,
        "redirect_uris": uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",  # a public client: PKCE, no secret
    }
    return JSONResponse(answer, status_code=201, headers=_NO_STORE)


# --- authorization -------------------------------------------------------------------------------


class AuthorizeParams(BaseModel):
    """An authorization request's parameters, as the assistant sent them (S3-06)."""

    client_id: str
    redirect_uri: str | None = None
    response_type: str | None = None
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    state: str | None = None
    scope: str | None = None
    resource: str | None = None


class Refused(Exception):
    """An authorization request that can be answered at its redirect URI."""

    def __init__(self, uri: str, error: str, description: str) -> None:
        super().__init__(description)
        self.uri, self.error, self.description = uri, error, description


def resource_ok(base: str, value: str | None) -> bool:
    """Absent, or this API's `/mcp` (or its origin), as RFC 8707 resource indicators."""
    if value is None:
        return True
    parts = urlsplit(value.rstrip("/"))
    if parts.query or parts.fragment:
        return False
    canonical = f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path}"
    return canonical in {base, resource(base)}


async def checked(request: Request, p: AuthorizeParams) -> tuple[OAuthClient, str]:
    """The client and redirect URI of a request: BadRequest (never a redirect) when either is
    wrong; Refused, for the redirect URI, when anything else is."""
    try:
        client = await store(request).client(UUID(p.client_id))
    except ValueError:
        client = None
    if client is None:
        raise BadRequest("This assistant isn't registered here: connect it again")
    uri = p.redirect_uri
    if uri is None and len(client.redirect_uris) == 1:
        uri = client.redirect_uris[0]
    if uri is None or uri not in client.redirect_uris:  # exact match only
        raise BadRequest("This sign-in's return address isn't one the assistant registered")
    if p.response_type != "code":
        raise Refused(uri, "unsupported_response_type", "Only response_type=code")
    if p.code_challenge_method != "S256" or not _CHALLENGE.match(p.code_challenge or ""):
        raise Refused(uri, "invalid_request", "PKCE with code_challenge_method=S256 is required")
    if not resource_ok(issuer(), p.resource):
        raise Refused(uri, "invalid_target", "Tokens here are only for this server's /mcp")
    return client, uri


def back(uri: str, state: str | None, **params: str) -> str:
    """`uri` with the response parameters, the issuer (RFC 9207) and the client's state."""
    extra = {**params, "iss": issuer(), **({"state": state} if state is not None else {})}
    return uri + ("&" if urlsplit(uri).query else "?") + urlencode(extra)


@public.get("/oauth/authorize")
async def authorize(request: Request, p: Annotated[AuthorizeParams, Query()]) -> Response:
    """Checks the request, then the console asks the owner (its `/assistants/authorize`)."""
    issuer()
    try:
        _, uri = await checked(request, p)
    except Refused as e:
        url = back(e.uri, p.state, error=e.error, error_description=e.description)
        return RedirectResponse(url, 302)
    console = settings.console_base_url()
    if console is None:
        raise ServiceUnavailable("The console's address isn't set (CONSOLE_BASE_URL)")
    query = urlencode(p.model_dump(exclude_none=True) | {"redirect_uri": uri})
    return RedirectResponse(f"{console.rstrip('/')}/assistants/authorize?{query}", 302)


# --- consent on the console: /owner/oauth --------------------------------------------------------

routes = owner_router()


class AuthorizeRequestOut(BaseModel):
    """What the owner is asked to approve."""

    client_name: str
    redirect_host: str
    """Where the sign-in returns to, shown so the owner can tell a look-alike."""


class AuthorizeIn(AuthorizeParams):
    approve: bool


class AuthorizeOut(BaseModel):
    redirect_to: str
    """Where the console sends the browser: the assistant, with a code or `access_denied`."""


async def _consent_check(request: Request, p: AuthorizeParams) -> tuple[OAuthClient, str]:
    issuer()
    try:
        return await checked(request, p)
    except Refused as e:
        raise BadRequest(e.description) from None


@routes.get("/oauth/request")
async def authorize_request(
    request: Request, p: Annotated[AuthorizeParams, Query()], owner: OwnerCtx
) -> AuthorizeRequestOut:
    """The assistant asking to sign in as the calling owner; 400 when the request is wrong."""
    client, uri = await _consent_check(request, p)
    return AuthorizeRequestOut(client_name=client.name, redirect_host=origin(uri))


@routes.post("/oauth/authorize")
async def decide(
    body: AuthorizeIn, request: Request, response: Response, owner: OwnerCtx
) -> AuthorizeOut:
    """The owner's answer: approving makes (or keeps) the grant and a code for it, single use
    for CODE_TTL seconds."""
    response.headers["Cache-Control"] = "no-store"
    client, uri = await _consent_check(request, body)
    if not body.approve:
        return AuthorizeOut(
            redirect_to=back(uri, body.state, error="access_denied", error_description="Denied")
        )
    code = secrets.token_urlsafe(32)
    made = await store(request).approve(
        client.id, owner.owner_id, _sha(code), uri, body.code_challenge or ""
    )
    if not made:
        raise Unauthorized("This owner isn't active")
    _log.info(
        "mcp oauth approved", extra={"owner": str(owner.owner_id), "oauth_client": str(client.id)}
    )
    return AuthorizeOut(redirect_to=back(uri, body.state, code=code))


@routes.get("/assistants")
async def list_assistants(request: Request, owner: OwnerCtx) -> list[AssistantOut]:
    """The assistants the calling owner approved and hasn't revoked, newest first."""
    return await store(request).assistants(owner.owner_id)


@routes.patch("/assistants/{grant_id}", status_code=204)
async def set_assistant_right(
    grant_id: UUID, body: MayCreateIn, request: Request, owner: OwnerCtx
) -> None:
    """Whether a signed-in assistant may create clients without asking (issue 559); it goes with
    the sign-in, so allowing the assistant again after signing it out starts at off."""
    if not await store(request).let_create(owner.owner_id, grant_id, body.may_create_clients):
        raise NotFound("No such assistant")
    _log.info(
        "mcp oauth assistant may%s create clients",
        "" if body.may_create_clients else " not",
        extra={"owner": str(owner.owner_id), "grant": str(grant_id)},
    )


@routes.delete("/assistants/{grant_id}", status_code=204)
async def revoke_assistant(grant_id: UUID, request: Request, owner: OwnerCtx) -> None:
    """Sign an assistant out: its next `/mcp` call is 401. 404 for another owner's."""
    if not await store(request).revoke_for_owner(owner.owner_id, grant_id):
        raise NotFound("No such assistant")
    _log.info("mcp oauth revoked", extra={"owner": str(owner.owner_id), "grant": str(grant_id)})


# --- token and revocation ------------------------------------------------------------------------


async def _form(request: Request) -> dict[str, str] | None:
    """An `application/x-www-form-urlencoded` body; None when it isn't one, or repeats a key."""
    if not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        return None
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return None
    try:
        pairs = parse_qsl(raw.decode(), keep_blank_values=False, strict_parsing=False)
    except UnicodeDecodeError:
        return None
    found = dict(pairs)
    return found if len(found) == len(pairs) else None


def _tokens(grant_id: UUID) -> tuple[dict[str, Any], str, str]:
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    body = {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "refresh_token": refresh,
        "scope": SCOPE,
    }
    return body, _sha(access), _sha(refresh)


async def _redeem(request: Request, form: dict[str, str], client_id: UUID) -> Taken | JSONResponse:
    code = form["grant_type"] == "authorization_code"
    kind, field = ("code", "code") if code else ("refresh", "refresh_token")
    raw = form.get(field)
    if not raw:
        return _oauth_error("invalid_request", f"Send the {field}")
    if kind == "code" and not _PKCE.match(form.get("code_verifier", "")):
        return _oauth_error("invalid_request", "Send the PKCE code_verifier")
    taken = await store(request).take(_sha(raw), kind)
    if taken is None or taken.client_id != client_id:
        return _oauth_error("invalid_grant", "Unknown, or for another client")
    if taken.reused:  # replayed: whoever holds a copy loses the grant too
        await store(request).revoke(taken.grant_id)
        extra = {"grant": str(taken.grant_id)}
        _log.warning("mcp oauth %s reused: grant revoked", kind, extra=extra)
        return _oauth_error("invalid_grant", "Already used")
    if taken.expired or not taken.live:
        return _oauth_error("invalid_grant", "Expired or revoked")
    if kind == "code":
        if form.get("redirect_uri", taken.redirect_uri) != taken.redirect_uri:
            return _oauth_error("invalid_grant", "redirect_uri differs from the authorization's")
        expected = taken.code_challenge or ""
        if not hmac.compare_digest(s256(form["code_verifier"]), expected):
            return _oauth_error("invalid_grant", "The code_verifier doesn't match")
    return taken


@public.post("/oauth/token")
async def token(request: Request) -> Response:
    base = issuer()
    if _limited(request):
        raise TooManyRequests(retry_after=60)
    form = await _form(request)
    if form is None:
        return _oauth_error("invalid_request", "Send a form-encoded body, each parameter once")
    if form.get("grant_type") not in {"authorization_code", "refresh_token"}:
        return _oauth_error("unsupported_grant_type", "authorization_code or refresh_token")
    try:
        client_id = UUID(form.get("client_id", ""))
    except ValueError:
        return _oauth_error("invalid_client", "Send the client_id you registered", 401)
    if not resource_ok(base, form.get("resource")):
        return _oauth_error("invalid_target", "Tokens here are only for this server's /mcp")
    taken = await _redeem(request, form, client_id)
    if isinstance(taken, JSONResponse):
        return taken
    body, access, refresh = _tokens(taken.grant_id)
    await store(request).issue(taken.grant_id, access, refresh)
    return JSONResponse(body, headers=_NO_STORE)


@public.post("/oauth/revoke")
async def revoke(request: Request) -> Response:
    """RFC 7009: revoking an access or refresh token signs its assistant out (the whole grant).
    200 for an unknown token too, so it tells nothing."""
    issuer()
    if _limited(request):
        raise TooManyRequests(retry_after=60)
    form = await _form(request)
    if form is None or not form.get("token"):
        return _oauth_error("invalid_request", "Send the token, form-encoded")
    found = await store(request).find(_sha(form["token"]))
    if found is not None and str(found[1]) == form.get("client_id"):
        await store(request).revoke(found[0])
        _log.info("mcp oauth token revoked", extra={"grant": str(found[0])})
    return Response(status_code=200, headers=_NO_STORE)


def limit() -> RateLimit:
    return RateLimit(*RATE_IP)
