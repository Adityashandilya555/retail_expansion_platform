"""Request context (#21): which client a request is for, and that client's resources.

The client comes only from the JWT claim `client` (its registry slug), never from the path, query
or body, so a token can only reach its own client's database and Operaton: another client's ids
simply don't exist there (404). Tokens are issued by `zm_api.auth` (#22): HS256 with
`JWT_SECRET`, claims `{sub, kind: "client" | "owner", client, exp}`. A missing or invalid token is
401; a valid token of the wrong kind (owner on `/app`, client on `/owner`) is 403.

A third kind, `preview` (#42), is an owner looking at a client's draft as one persona: `{sub: the
owner, kind: "preview", client, as: {memberships, roles}, label, exp}`, 15 minutes (a token made
before #528 has `as: {department, level}`, still read as that one membership). It passes
only on the reads in `PREVIEW_ROUTES` (by route template and method), which answer it from the
draft and fixtures; every other route is 403, so a new `/app` route is closed to previews until
it is added there, and a preview never reads a client's real cases or people.

The preview studio (S3-42) switches what a preview shows without a new token: the token carries
the owner's grant and its role is only the default. Headers on each read pick the persona, the
mock data's seed and the release (`PREVIEW_HEADERS`, `_studio`).
"""

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Annotated, Any, Protocol
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, Request
from sqlalchemy import URL, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import db_tls, secrets, settings
from zm_api.errors import Forbidden, ServiceUnavailable, Unauthorized, UnprocessableContent
from zm_api.logs import client as client_var
from zm_api.operaton import OperatonClient
from zm_api.registry import Client, get_client, is_slug
from zm_api.storage import Storage
from zm_api.templates import TemplateRow

SERVICE_ACCOUNT = "zm-service"  # ZM_ADMIN_USER_ID on every client's Operaton (#25)
VAULT_POOL = 5  # connections per client vault engine, in each API process
POOL_WAIT = 5  # seconds a request waits for one of them; then 503 (`errors._busy`, #749)
PAUSED = "This workspace is paused. Ask your administrator."
"""A revoked client (an unpaid bill): sign-in and every request say so, nothing else."""
PREVIEW = "preview"
"""`Problem.code` of every 403 a preview token gets (#185): the shell says "off in preview"."""
PREVIEW_ROUTES = frozenset(
    {
        "/app/me",
        "/app/ui",
        "/app/tasks",
        "/app/tasks/{task_id}",
        "/app/cases",
        "/app/cases/{code}",
        "/app/kpis",
        "/app/activity",
        "/app/search",
    }
)
"""The only routes a preview token (#42) reaches, GET/HEAD only: each answers it from the draft
and fixtures (`zm_api.preview`). Add a route here only once it does."""


class Registry(Protocol):
    """Where client rows come from: `PlatformRegistry` in production, fakes in unit tests."""

    async def __call__(self, slug: str) -> Client | None: ...

    async def by_code(self, workspace_code: str) -> Client | None: ...


class Sources(Protocol):
    """What the agent may read beyond its own client (#227): another client's published release
    and the saved templates. Owners are platform-wide, so any owner may read; never a draft or a
    case."""

    async def release(self, client: str, version: int) -> dict[str, Any]:
        """That release's `workflow`; 404 `No release v<n> of <client>`."""
        ...

    async def templates(self) -> list[TemplateRow]: ...


class WorkingCopy(Protocol):
    """A workflow the agent's tools read and edit in place of the draft: what a client admin is
    changing (`zm_api.flow_requests`), which the draft never sees."""

    async def read(self) -> tuple[dict[str, Any], str]:
        """The workflow and its sha256, as `drafts.read`."""
        ...

    async def apply(
        self,
        tool: str,
        patch: Callable[[dict[str, Any]], list[dict[str, Any]]],
        summary: str,
        draft_sha256: str | None,
    ) -> Any:
        """As `drafts.apply_change`: None when nothing changed."""
        ...


@dataclass(frozen=True)
class ClientContext:
    client: Client
    db: AsyncEngine  # the client's database as role zm_api
    operaton: OperatonClient  # the client's own engine as its service account
    bucket: str | None
    storage: Storage | None = None
    """The client's bucket (#51); None for a workspace without Storage (qsr-local, D11)."""
    sources: Sources | None = None
    """Cross-client reads for an owner's tools (#227); None where there is no owner (client
    sign-in). Set by `dataclasses.replace` on a copy that shares the engines."""
    working: WorkingCopy | None = None
    """What the agent's tools work on instead of the draft; set like `sources`."""

    async def aclose(self) -> None:
        await self.operaton.aclose()
        if self.storage is not None:
            await self.storage.aclose()
        await self.db.dispose()


@dataclass(frozen=True)
class Seat:
    """One department level a preview persona holds, as a person's membership."""

    department: str
    level: int
    region: str | None = None
    """The membership's region (issue 256): a key of the release's `org.regions`."""


@dataclass(frozen=True)
class Preview:
    """Who a preview token (#42) looks at the draft as: a set of department levels and roles, as
    a person can hold (#528). None of either: nobody can be previewed as that."""

    seats: tuple[Seat, ...]
    """The department levels held, one per department, the first the persona's home."""
    label: str
    """e.g. "Legal L1": the persona's name for the shell's banner."""
    roles: tuple[str, ...] = ()
    """Keys of the release's `org.roles` the persona holds."""
    seed: int = 0
    """The mock data's seed (S3-42)."""
    live: bool = False
    """Show the active release instead of the draft, over the same mock data (S3-42)."""
    initiator: bool = False
    """"Initiator only" (S3-42): someone who only starts cases and follows the ones they started;
    `seats` become the first flow's starter group (`zm_api.preview`)."""

    @classmethod
    def of(
        cls,
        department: str,
        level: int,
        label: str = "",
        *,
        region: str | None = None,
        role: str | None = None,
    ) -> "Preview":
        """One department level, maybe in a region and holding one role: a persona before #528."""
        return cls((Seat(department, level, region),), label, (role,) if role else ())

    @property
    def levels(self) -> dict[str, int]:
        """Department → the persona's level in it."""
        return {s.department: s.level for s in self.seats}

    @property
    def top(self) -> int:
        """The persona's highest level; 0 with none."""
        return max((s.level for s in self.seats), default=0)


@dataclass(frozen=True)
class OwnerContext:
    """A platform owner (owner console); deliberately has no client resources."""

    owner_id: UUID


def _asyncpg(dsn: str) -> URL:
    """Any Postgres DSN (`postgres://`, `postgresql://`, any driver) on asyncpg."""
    return make_url(dsn).set(drivername="postgresql+asyncpg")


def _resources(row: Client) -> tuple[str | bytes | None, ...]:
    """What a ClientContext is built from; other row changes (name, updated_at) don't rebuild it."""
    return row.operaton_url, row.secrets, row.bucket, row.supabase_ref


def _storage(row: Client, sealed: dict[str, Any]) -> Storage | None:
    """The bucket through Storage, with the sealed service key, at the sealed `storage_url`
    (local, #51) or the client's Supabase project; None without a key or a URL."""
    key = sealed.get("service_role_key")
    url = sealed.get("storage_url") or (
        f"https://{row.supabase_ref}.supabase.co" if row.supabase_ref else None
    )
    if not (key and url and row.bucket):
        return None
    return Storage(
        url, key, row.bucket, client=row.slug, public_url=sealed.get("storage_public_url")
    )


def open_context(row: Client, **pool: Any) -> ClientContext:
    """A client's own vault engine (`pool`: its pool options) and Operaton
    client, from its registry row; 503 without its secrets or Operaton URL. The caller closes
    them (`aclose`)."""
    if not row.operaton_url or not row.secrets:
        raise ServiceUnavailable("This workspace isn't available yet")
    sealed = secrets.unseal(row.secrets)
    return ClientContext(
        client=row,
        db=db_tls.engine(_asyncpg(sealed["zm_api_dsn"]), **pool),
        operaton=OperatonClient(
            row.operaton_url,
            auth=(SERVICE_ACCOUNT, sealed["service_account_password"]),
            client=row.slug,
        ),
        bucket=row.bucket,
        storage=_storage(row, sealed),
    )


class Resolver:
    """Slug (or workspace code) → ClientContext. Registry rows, and names no client has, are cached
    for `ttl` seconds, `max_rows` of them at most (issue 677: the least recently used goes); each
    client's engine and Operaton client are built lazily, rebuilt when the row's resources change,
    and closed when evicted. Registry queries run outside the lock with a timeout, so a slow
    control-plane database answers 503 instead of holding up every other client."""

    def __init__(
        self,
        lookup: Registry | Callable[[str], Awaitable[Client | None]],
        *,
        ttl: float = 60.0,
        max_clients: int = 32,
        max_rows: int = 1024,
        lookup_timeout: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lookup, self._ttl, self._max, self._clock = lookup, ttl, max_clients, clock
        self._lookup_timeout, self._max_rows = lookup_timeout, max_rows
        self._rows: OrderedDict[str, tuple[float, Client | None]] = OrderedDict()
        self._live: OrderedDict[str, ClientContext] = OrderedDict()
        # shortcut: one lock for all clients' resources; per-slug locks if it shows up in latency
        self._lock = asyncio.Lock()

    async def _query(self, query: Awaitable[Client | None]) -> Client | None:
        try:
            async with asyncio.timeout(self._lookup_timeout):
                return await query
        except TimeoutError:
            raise ServiceUnavailable("The workspace registry isn't answering") from None

    def _remember(self, slug: str, row: Client | None) -> None:
        self._rows[slug] = (self._clock(), row)
        self._rows.move_to_end(slug)
        while len(self._rows) > self._max_rows:
            self._rows.popitem(last=False)

    async def resolve(self, slug: str) -> ClientContext | None:
        if not is_slug(slug):
            return None
        cached = self._rows.get(slug)
        if cached is not None and self._clock() - cached[0] < self._ttl:
            row = cached[1]
            self._rows.move_to_end(slug)
        else:
            row = await self._query(self._lookup(slug))
            self._remember(slug, row)
        return None if row is None else await self.context(row)

    def forget(self, slug: str) -> None:
        """Drop a client's cached row: its next request reads the registry (a status change)."""
        self._rows.pop(slug, None)

    async def find_code(self, workspace_code: str) -> Client | None:
        """The client row for a workspace code (sign-in); always asks the registry."""
        row = await self._query(self._lookup.by_code(workspace_code))  # type: ignore[union-attr]
        if row is not None:
            self._remember(row.slug, row)
        return row

    async def context(self, row: Client) -> ClientContext:
        """The live resources of a ready client; 503 while it isn't ready."""
        if row.status == "revoked":
            raise Forbidden(PAUSED)
        if row.status != "ready":
            raise ServiceUnavailable("This workspace isn't available yet")
        slug = row.slug
        async with self._lock:
            ctx = self._live.get(slug)
            if ctx is not None and _resources(ctx.client) == _resources(row):
                if ctx.client != row:
                    ctx = self._live[slug] = replace(ctx, client=row)
                self._live.move_to_end(slug)
                return ctx
            if ctx is not None:
                await self._live.pop(slug).aclose()
            ctx = self._live[slug] = open_context(
                row, pool_size=VAULT_POOL, max_overflow=0, pool_timeout=POOL_WAIT
            )
            # shortcut: closing on eviction or a resource change can cut off a request still using
            # the old resources; fine while max_clients is far above the client count, refcount
            # them if not.
            while len(self._live) > self._max:
                await self._live.popitem(last=False)[1].aclose()
            return ctx

    async def aclose(self) -> None:
        async with self._lock:
            while self._live:
                await self._live.popitem()[1].aclose()
        close = getattr(self._lookup, "aclose", None)
        if close is not None:
            await close()


class PlatformRegistry:
    """The control-plane database (`PLATFORM_DATABASE_URL`): client rows for the Resolver, and
    the engine for the owner tables. Created on first use, disposed by `aclose` (called from
    `Resolver.aclose` at shutdown)."""

    def __init__(self) -> None:
        self._engine: AsyncEngine | None = None

    def engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = db_tls.engine(settings.platform_database_url(), pool_size=5)
        return self._engine

    async def __call__(self, slug: str) -> Client | None:
        async with self.engine().connect() as conn:
            return await get_client(conn, "slug", slug)

    async def by_code(self, workspace_code: str) -> Client | None:
        async with self.engine().connect() as conn:
            return await get_client(conn, "workspace_code", workspace_code)

    async def aclose(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None


def _claims(request: Request, kind: str) -> dict[str, Any]:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not value:
        raise Unauthorized()
    try:
        claims = jwt.decode(
            value, settings.jwt_secret(), algorithms=["HS256"], options={"require": ["exp", "sub"]}
        )
    except jwt.PyJWTError:
        raise Unauthorized() from None
    if claims.get("kind") not in {"client", "owner", "preview"}:
        raise Unauthorized()
    if claims["kind"] == "preview" and kind == "client":
        if request.method not in {"GET", "HEAD"}:
            raise Forbidden("A preview is read-only", code=PREVIEW)
        route = request.scope.get("route")  # set by FastAPI when the route matched
        if getattr(route, "path", None) not in PREVIEW_ROUTES:
            raise Forbidden("This isn't part of the preview", code=PREVIEW)
        return claims
    if claims["kind"] != kind:
        raise Forbidden("This sign-in can't be used here")
    return claims


async def owner_active(platform: PlatformRegistry, owner_id: UUID, made: float = 0) -> bool:
    """Whether the owner may still use the console, read on every request: a suspension counts at
    once (issue 679), and so does a sign-out everywhere or a new password, for a token made before
    it (issue 727). The connection is back in the pool before the route runs."""
    async with platform.engine().connect() as conn:
        found = await conn.execute(
            text(
                "select 1 from platform.owners where id = :id and status = 'active'"
                " and (sessions_from is null or sessions_from <= :made)"
            ),
            {"id": owner_id, "made": datetime.fromtimestamp(made, UTC)},
        )
        return found.first() is not None


async def _owner(request: Request, claims: dict[str, Any]) -> UUID:
    """The active owner a token belongs to, or 401."""
    try:
        owner_id = UUID(claims["sub"])
    except ValueError:
        raise Unauthorized() from None
    made = claims.get("made")  # a token from before this was kept counts as an old one
    made = made if isinstance(made, int | float) else 0
    if not await owner_active(request.app.state.platform, owner_id, made):
        raise Unauthorized()
    return owner_id


def _before(claims: dict[str, Any], since: datetime | None) -> bool:
    """Whether the token was made before `since`; one that doesn't say when counts as old."""
    made = claims.get("made")
    return since is not None and (
        not isinstance(made, int | float) or datetime.fromtimestamp(made, UTC) < since
    )


async def client_context(request: Request) -> ClientContext:
    claims = _claims(request, "client")
    if claims["kind"] == "preview":  # it ends with the owner who opened it
        await _owner(request, claims)
    slug = claims.get("client")
    if not isinstance(slug, str):
        raise Unauthorized()
    resolver: Resolver = request.app.state.resolver
    ctx = await resolver.resolve(slug)
    if ctx is None:  # the client was removed after the token was issued
        raise Unauthorized()
    if claims["kind"] == "client" and _before(claims, ctx.client.sessions_from):
        raise Unauthorized()
    request.state.client = slug  # for the request log line
    client_var.set(slug)  # for anything else this request logs
    return ctx


def user_id(request: Request) -> UUID:
    """The signed-in client user (`sub`); use after ClientCtx, which has checked the token.
    A preview token is nobody in the client: 403."""
    claims = _claims(request, "client")
    if claims["kind"] == "preview":
        raise Forbidden("This isn't part of the preview", code=PREVIEW)
    try:
        return UUID(claims["sub"])
    except ValueError:
        raise Unauthorized() from None


def viewer(request: Request) -> UUID | Preview:
    """Who a read is for: the signed-in user, or the persona a preview token looks as."""
    claims = _claims(request, "client")
    if claims["kind"] != "preview":
        return user_id(request)
    label = claims.get("label")
    found = token_persona(claims.get("as"))
    if found is None or not isinstance(label, str):
        raise Unauthorized()
    return _studio(request, replace(found, label=label))


def token_persona(claim: object) -> Preview | None:
    """A preview token's `as`: `{memberships: [{department, level, region}], roles}` (#528), or
    one `{department, level}` as tokens made before it; None when malformed."""
    if not isinstance(claim, dict):
        return None
    if "memberships" not in claim:
        claim = {"memberships": [claim], "roles": []}
    held, roles = claim.get("memberships"), claim.get("roles", [])
    if not isinstance(held, list) or not isinstance(roles, list):
        return None
    seats = []
    for m in held:
        if (
            not isinstance(m, dict)
            or not isinstance(m.get("department"), str)
            or type(m.get("level")) is not int
            or not isinstance(m.get("region"), str | None)
        ):
            return None
        seats.append(Seat(m["department"], m["level"], m.get("region")))
    if not all(isinstance(r, str) for r in roles) or not (seats or roles):
        return None
    return Preview(tuple(seats), "", tuple(roles))


def persona_claim(who: Preview) -> dict[str, Any]:
    """`who` as a preview token's `as` (`token_persona` reads it back)."""
    return {
        "memberships": [
            {"department": s.department, "level": s.level, "region": s.region} for s in who.seats
        ],
        "roles": list(who.roles),
    }


PREVIEW_HEADERS = ("X-Preview-As", "X-Preview-Seed", "X-Preview-Release")
"""What the preview studio (S3-42) switches a preview by, on any read."""
_SEAT = re.compile(r"^([a-z][a-z0-9_]{0,39}):([1-9][0-9]?)(?:@([a-z][a-z0-9]{0,29}))?$")
_ROLE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_SEATS = 20
"""The most department levels or roles one persona key names."""
PERSONA_FORMAT = (
    "`initiator`, or department levels and roles: `<department>:<level>[@<region>]`, more after"
    " `,`, then `+<role>` for each role held, e.g. `legal:3,design:3+bd_admin` or `+cfo`"
)


def parse_persona(asked: str) -> Preview | None:
    """An `X-Preview-As` key (`zm_api.preview.key` writes them; #528 added several department
    levels and roles): `initiator`, `legal:2@west+legal_head`, `legal:3,design:3`, `+cfo`. None
    when malformed; the label is the bare key, `zm_api.preview.persona` names it."""
    if asked == "initiator":
        return Preview((), "Initiator only", initiator=True)
    held, *roles = asked.split("+")
    parts = held.split(",") if held else []
    if not (parts or roles) or len(parts) > MAX_SEATS or len(roles) > MAX_SEATS:
        return None
    seats = []
    for part in parts:
        match = _SEAT.match(part)
        if match is None:
            return None
        seats.append(Seat(match[1], int(match[2]), match[3]))
    if not all(_ROLE.match(r) for r in roles):
        return None
    return Preview(tuple(seats), asked, tuple(roles))


def _studio(request: Request, default: Preview) -> Preview:
    """The token's persona, switched by the preview studio's headers (S3-42); 422 when
    malformed. The persona is checked against the release by `zm_api.preview`."""
    found = default
    asked = request.headers.get("x-preview-as")
    if asked:
        parsed = parse_persona(asked)
        if parsed is None:
            raise UnprocessableContent(f"X-Preview-As is {PERSONA_FORMAT}")
        found = replace(found, initiator=True) if parsed.initiator else parsed
    seed = request.headers.get("x-preview-seed", "0")
    if not seed.isdigit() or len(seed) > 6:
        raise UnprocessableContent("X-Preview-Seed is a number from 0 to 999999")
    release = request.headers.get("x-preview-release", "draft")
    if release not in {"draft", "live"}:
        raise UnprocessableContent("X-Preview-Release is `draft` or `live`")
    return replace(found, seed=int(seed), live=release == "live")


async def owner_context(request: Request) -> OwnerContext:
    return OwnerContext(owner_id=await _owner(request, _claims(request, "owner")))


ClientCtx = Annotated[ClientContext, Depends(client_context)]
UserId = Annotated[UUID, Depends(user_id)]
Viewer = Annotated[UUID | Preview, Depends(viewer)]
OwnerCtx = Annotated[OwnerContext, Depends(owner_context)]


# Route namespaces (#21): `/auth/*` and `/owner/auth/*` are sign-in (plain APIRouters); `/app/*` and
# `/owner/*` routers come from these, so every route on them needs the right token even without a
# Ctx parameter.
def client_router() -> APIRouter:
    return APIRouter(prefix="/app", tags=["app"], dependencies=[Depends(client_context)])


def owner_router() -> APIRouter:
    return APIRouter(prefix="/owner", tags=["owner"], dependencies=[Depends(owner_context)])
