"""Sign-in (#22): client users (workspace code + email + password) and platform owners.

- Access token: HS256 JWT on `JWT_SECRET`, `{sub, kind, client?, exp}`, `JWT_ACCESS_TTL_MIN`.
  The apps keep it in memory only.
- Refresh token: random, stored as a sha256 hash, sent as an httpOnly, Secure, SameSite=Strict
  cookie scoped to the auth paths, `JWT_REFRESH_TTL_DAYS`. Each refresh rotates it inside its
  family; presenting a rotated or revoked token again revokes the whole family.
- Every failed sign-in (unknown workspace, unknown email, wrong password, not active) is the same
  401, after the same password-hashing work.
- Sign-ins are limited by address and by account, before anything is looked up (issue 673). No
  limit outlives its window, and a browser that signed in to the account before has its own
  (`_Tokens.device`), so other people's attempts never use it up.
"""

import asyncio
import hashlib
import logging
import math
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.background import BackgroundTask

from zm_api import releases, settings, visitor
from zm_api.brand import WORKSPACE_TTL, BrandOut, brand_out
from zm_api.context import (
    PAUSED,
    ClientCtx,
    OwnerCtx,
    Preview,
    Resolver,
    UserId,
    Viewer,
    client_router,
    owner_router,
    persona_claim,
)
from zm_api.errors import (
    Forbidden,
    NotFound,
    ServiceUnavailable,
    TooManyRequests,
    Unauthorized,
)
from zm_api.registry import Client
from zm_schema.models import Backdrop

_hasher = PasswordHasher()  # argon2id
_SPARE = _hasher.hash(secrets.token_urlsafe(16))  # verified against when there's no user
WRONG_CLIENT = "Wrong workspace code, email or password"
WRONG_OWNER = "Wrong email or password"
NOT_OPEN = "This workspace isn't open yet"


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def _verify(password_hash: str | None, password: str) -> bool:
    """Always does the hashing work, so an unknown email takes as long as a wrong password."""
    try:
        return _hasher.verify(password_hash or _SPARE, password) and password_hash is not None
    except (VerificationError, InvalidHashError):
        return False


HASHERS = 2
WAITING = 40
_pool = ThreadPoolExecutor(max_workers=HASHERS, thread_name_prefix="zm-hash")
_hashing = 0


async def _off_loop[T](fn: Callable[..., T], *args: Any) -> T:
    """`fn` (password hashing) on its own few threads, so other requests go on meanwhile; 503 once
    too many wait. Never call it inside a database transaction."""
    global _hashing
    if _hashing >= HASHERS + WAITING:
        raise ServiceUnavailable("Too many sign-ins at once", headers={"Retry-After": "5"})
    _hashing += 1
    try:
        return await asyncio.get_running_loop().run_in_executor(_pool, fn, *args)
    finally:
        _hashing -= 1


class RateLimit:
    """At most `limit` hits per `window` seconds per key (client IP).
    shortcut: in memory, per process; move to the database or Redis with more than one replica."""

    def __init__(
        self, limit: int, window: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._limit, self._window, self._clock = limit, window, clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()  # least recently used first
        self._shared: dict[int, deque[float]] = {}

    MAX_KEYS = 10_000
    """The most keys with a count of their own. Only one with no hit in the window makes room, so
    many new keys never reset another's count; while there is none, new keys share `SHARED`."""
    SHARED = 50_000
    """Counts that new keys share, picked by a hash that differs in each process, while the map is
    full: nobody new is kept out unless those run out too."""

    def allow(self, key: str) -> bool:
        now = self._clock()
        if key not in self._hits:
            while self._hits and self._idle(next(iter(self._hits.values())), now):
                self._hits.popitem(last=False)
        slot = hash(key) % self.SHARED
        if slot in self._shared and self._idle(self._shared[slot], now):
            del self._shared[slot]
        # a shared count goes on until its window ends, also once there is room again
        if key in self._hits or (len(self._hits) < self.MAX_KEYS and slot not in self._shared):
            hits = self._hits.setdefault(key, deque())
            self._hits.move_to_end(key)
        else:
            hits = self._shared.setdefault(slot, deque())
        while hits and now - hits[0] >= self._window:
            hits.popleft()
        if len(hits) >= self._limit:
            return False
        hits.append(now)
        return True

    def _idle(self, hits: deque[float], now: float) -> bool:
        return not hits or now - hits[-1] >= self._window

    def wait(self, key: str) -> int:
        """Whole seconds until `key`, now refused, is allowed again."""
        hits = self._hits.get(key) or self._shared.get(hash(key) % self.SHARED)
        left = self._window - (self._clock() - hits[0]) if hits else 0
        return max(1, math.ceil(left))


SIGN_IN_ADDRESS = (60, 60.0)
"""Sign-ins and accepted invites per address: an office signs in from one."""
SIGN_IN_ACCOUNT = (10, 900.0)
"""Sign-ins per account, successful ones too; and per browser that signed in to it before."""
DEVICE_DAYS = 180
DEVICE_ACCOUNTS = 5
"""How many accounts a browser is remembered for: people switch between workspaces."""
SESSIONS = (300, 60.0)
"""Refreshes and sign-outs per address, before the client is looked up (issue 677). High: an office
shares one address, and a refused refresh signs its tab out."""


# --- API shapes (they become the generated TS client's types) ---------------------------------


class WorkspaceIn(BaseModel):
    workspace_code: str = Field(min_length=1, max_length=64)


class WorkspaceOut(BaseModel):
    client_name: str
    theme: str
    """Theme preset key (D19), e.g. `quartz`."""
    accent: str | None
    """The client's default accent; null = the preset's own."""
    brand: BrandOut
    """The logo and mark, behind links that expire in minutes; never the images (S3-39)."""


class LoginIn(BaseModel):
    workspace_code: str = Field(min_length=1, max_length=64)
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=256)


class InviteAcceptIn(BaseModel):
    token: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=12, max_length=256)


class OwnerLoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=256)


class TokenOut(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    """Seconds until the access token expires; refresh before then."""


class SignInStep(BaseModel):
    """What the right password answers: the code is asked for next."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    step: Literal["code", "setup"]
    """`setup`: there is no second step yet, so it is set up first."""
    ticket: str
    secret: str | None = None
    """For `setup`: what the authenticator app is given, to type in."""
    link: str | None = None
    """The same as an `otpauth:` link, which an authenticator on this device opens."""


class Membership(BaseModel):
    department: str
    level: int
    scope: Literal["own", "department", "all"]
    region: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """Issue 256: a key of the published `org.regions`; only when the client set regions. Left
    out when unset, so a client without regions sees memberships exactly as before."""


class ClientInfo(BaseModel):
    slug: str
    name: str


class Preferences(BaseModel):
    """A user's appearance (#93, D19) and notification mail (S3-33); null = no choice yet (scheme:
    auto, accent: the client's, then the preset's). The shell skips accents it doesn't know, so
    the accent list lives only there."""

    color_scheme: Literal["light", "dark", "auto"] | None = None
    accent: str | None = Field(default=None, pattern=r"^[a-z]{2,20}$")
    backdrop: Backdrop | Literal["none"] | None = None
    """The moving background behind every page (D19c), or `none`; null = the client's."""
    email_notifications: Literal["on", "off"] | None = None
    """`off`: no notification mail (S3-33); the bell still lists them. null: no choice yet (on)."""


class PreferencesIn(Preferences):
    """The body of `PUT /app/me/preferences`: any other key is a 422, not silently dropped."""

    model_config = ConfigDict(extra="forbid")


class PreviewPersonaOut(BaseModel):
    key: str
    """What `X-Preview-As` takes (S3-42): `initiator`, or department levels and roles, e.g.
    `legal:2`, `legal:3,design:3` or `+cfo`."""
    label: str


class PreviewStudioOut(BaseModel):
    """What a preview shows and what it can switch to (S3-42)."""

    persona: str
    """The persona shown, as `PreviewPersonaOut.key`."""
    role: str
    """Its name, e.g. "Legal L1" or "Initiator only"."""
    personas: list[PreviewPersonaOut]
    """Every department level of the draft, each role holder and each person the brief says
    holds several, then "Initiator only"."""
    release: Literal["draft", "live"]
    seed: int
    placeholder_brand: bool
    """The client has no logo yet: the shell shows a generated placeholder mark."""


class Me(BaseModel):
    id: UUID
    email: str
    name: str
    is_client_admin: bool
    client: ClientInfo
    memberships: list[Membership]
    preferences: Preferences
    preview: bool = False
    """True under a preview token (#42): `name` is the mock person the draft is shown as, and
    nothing can be changed."""
    preview_as: PreviewStudioOut | None = None
    """Under a preview token: the persona, release and seed shown, and the personas (S3-42)."""
    access_pending: bool = False
    """Issue 332: a release is live and none of their memberships or roles is in it (a release
    dropped their department): they can sign in, and the shell says their access is being set up."""
    leads: bool = False
    """They have a Team page: level 2 or above somewhere, or a policy of the live release names
    them for steps that aren't theirs (issue 501)."""


def access_pending(workflow: Any, memberships: list[Membership], roles: list[str]) -> bool:
    """No department level and no role of the live release's org (`workflow`; none before the
    first publish: nothing to be pending on)."""
    if not workflow:
        return False
    org = workflow.get("org") or {}
    ladders = {d["key"]: {lv["n"] for lv in d["levels"]} for d in org.get("departments") or []}
    held = {r["key"] for r in org.get("roles") or []}
    return not any(m.level in ladders.get(m.department, ()) for m in memberships) and not (
        set(roles) & held
    )


class OwnerMe(BaseModel):
    id: UUID
    email: str
    name: str


# --- tokens -------------------------------------------------------------------------------------


def access_token(
    sub: UUID, kind: Literal["client", "owner"], client: str | None = None
) -> TokenOut:
    ttl = settings.jwt_access_ttl_min() * 60
    now = time.time()
    claims: dict[str, object] = {"sub": str(sub), "kind": kind, "exp": int(now) + ttl, "made": now}
    if client is not None:
        claims["client"] = client
    return TokenOut(access_token=jwt.encode(claims, settings.jwt_secret(), "HS256"), expires_in=ttl)


PREVIEW_TTL = 15 * 60


def preview_token(owner: UUID, client: str, role: Preview) -> TokenOut:
    """A read-only look at `client`'s draft as `role` (#42), all its department levels and roles;
    it can't be refreshed."""
    claims = {
        "sub": str(owner),
        "kind": "preview",
        "client": client,
        "as": persona_claim(role),
        "label": role.label,
        "exp": int(time.time()) + PREVIEW_TTL,
        "made": time.time(),
    }
    return TokenOut(
        access_token=jwt.encode(claims, settings.jwt_secret(), "HS256"), expires_in=PREVIEW_TTL
    )


@dataclass(frozen=True)
class _Tokens:
    """Where one kind of refresh token lives; table names are constants, never input."""

    table: str
    subject: str  # column pointing at the person
    people: str  # table of the people, with `status`
    cookie: str
    path: str
    device: str
    """The cookie naming the accounts this browser signed in to: it only chooses which limit counts
    its next sign-ins (issue 673), and never signs anyone in."""


CLIENT = _Tokens("app.refresh_tokens", "user_id", "app.users", "zm_refresh", "/auth", "zm_device")
OWNER = _Tokens(
    "platform.owner_refresh_tokens",
    "owner_id",
    "platform.owners",
    "zm_owner_refresh",
    "/owner/auth",
    "zm_owner_device",
)


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


async def _issue(
    conn: AsyncConnection, t: _Tokens, subject: UUID, family: UUID | None = None
) -> str:
    raw = secrets.token_urlsafe(32)
    expires = datetime.now(UTC) + timedelta(days=settings.jwt_refresh_ttl_days())
    await conn.execute(
        text(
            f"insert into {t.table} ({t.subject}, token_hash, family, expires_at)"
            " values (:s, :h, coalesce(:f, gen_random_uuid()), :e)"
        ),
        {"s": subject, "h": _sha(raw), "f": family, "e": expires},
    )
    return raw


async def _revoke_family(conn: AsyncConnection, t: _Tokens, family: UUID) -> None:
    await conn.execute(
        text(f"update {t.table} set revoked_at = now() where family = :f and revoked_at is null"),
        {"f": family},
    )


async def _rotate(
    conn: AsyncConnection, t: _Tokens, raw: str, *, released: bool = False
) -> tuple[UUID, str] | None:
    """(person, new raw token), or None. Reusing a spent token, or a person no longer active (nor,
    on a `released` client, a test user), revokes the whole family."""
    active = "p.status = 'active'" + (" and not p.rehearsal" if released else "")
    row = (
        (
            await conn.execute(
                text(
                    f"select r.id, r.{t.subject} as subject, r.family, r.revoked_at,"
                    f" r.expires_at > now() as live, {active} as active"
                    f" from {t.table} r join {t.people} p on p.id = r.{t.subject}"
                    " where r.token_hash = :h for update of r"
                ),
                {"h": _sha(raw)},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    if row["revoked_at"] is not None or not row["active"]:
        await _revoke_family(conn, t, row["family"])
        return None
    if not row["live"]:
        return None
    await conn.execute(
        text(f"update {t.table} set revoked_at = now() where id = :id"), {"id": row["id"]}
    )
    return row["subject"], await _issue(conn, t, row["subject"], row["family"])


async def _revoke(conn: AsyncConnection, t: _Tokens, raw: str) -> None:
    family = (
        await conn.execute(
            text(f"select family from {t.table} where token_hash = :h"), {"h": _sha(raw)}
        )
    ).scalar_one_or_none()
    if family is not None:
        await _revoke_family(conn, t, family)


def _set_cookie(response: Response, t: _Tokens, value: str) -> None:
    response.set_cookie(
        t.cookie,
        value,
        max_age=settings.jwt_refresh_ttl_days() * 86400,
        path=t.path,
        secure=True,
        httponly=True,
        samesite="strict",
    )


def _clear_cookie(response: Response, t: _Tokens) -> None:
    response.delete_cookie(t.cookie, path=t.path, secure=True, httponly=True, samesite="strict")


def _account(*parts: str) -> str:
    """One key per account, whether or not it exists. Workspace codes and emails are `citext`: case
    is folded as the database does it, one character to one."""
    return _sha("\0".join("".join(c.lower()[0] for c in p.strip()) for p in parts))


def _devices(request: Request, t: _Tokens) -> dict[str, str]:
    """The accounts this browser signed in to, the latest last, and its id for each."""
    try:
        claims = jwt.decode(
            request.cookies.get(t.device) or "",
            settings.jwt_secret(),
            algorithms=["HS256"],
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError:
        return {}
    return dict(claims["ids"]) if claims.get("kind") == "device" else {}


def _know(request: Request, response: Response, t: _Tokens, account: str) -> None:
    """Remember that this browser signed in to `account`, beside the few it knows; it keeps the id
    it has there."""
    age, known = DEVICE_DAYS * 86400, _devices(request, t)
    mine = known.pop(account, None) or secrets.token_urlsafe(16)
    ids = dict([*known.items(), (account, mine)][-DEVICE_ACCOUNTS:])
    claims = {"kind": "device", "ids": ids, "exp": int(time.time()) + age}
    response.set_cookie(
        t.device,
        jwt.encode(claims, settings.jwt_secret(), "HS256"),
        max_age=age,
        path=t.path,
        secure=True,
        httponly=True,
        samesite="strict",
    )


def _count(limit: RateLimit, key: str) -> None:
    if not limit.allow(key):
        raise TooManyRequests(retry_after=limit.wait(key))


def _admit(request: Request, t: _Tokens, account: str) -> None:
    """Counts a sign-in, or 429. Before any lookup, so the answer is the same for an account that
    doesn't exist."""
    _count(request.app.state.sign_in_address_limit, visitor.address(request))
    _count_account(request, t, account)


def _count_account(request: Request, t: _Tokens, account: str) -> None:
    device = _devices(request, t).get(account)
    _count(request.app.state.sign_in_limit, f"device {device}" if device else f"account {account}")


async def _look(resolver: Resolver, row: Client) -> tuple[str, str | None, dict[str, Any]]:
    """The client's theme preset and default accent for the sign-in screen (D19), from its active
    release (#23). Before the first publish, or if the vault doesn't answer within 2 s, the
    defaults: the sign-in screen must never fail because of its colours."""
    from zm_api.releases import active_release

    try:
        async with asyncio.timeout(2):
            ctx = await resolver.context(row)
            async with ctx.db.connect() as conn:
                release = await active_release(conn)
    except Exception:  # noqa: BLE001 - unreachable vault, bad secrets, timeout: never fail sign-in
        logging.getLogger("zm_api.auth").warning(
            "sign-in look: using defaults", extra={"client": row.slug}, exc_info=True
        )
        return "quartz", None, {}
    if release is None:
        return "quartz", None, {}
    theme, accent = release.ui.get("theme"), release.ui.get("accent")
    return (
        (theme if isinstance(theme, str) else "quartz"),
        (accent if isinstance(accent, str) else None),
        release.ui,
    )


# --- client users: /auth/* ----------------------------------------------------------------------

router = APIRouter(prefix="/auth", tags=["auth"])


def _client_cookie(request: Request) -> tuple[str, str]:
    slug, _, raw = (request.cookies.get(CLIENT.cookie) or "").partition(".")
    return slug, raw


@router.post("/workspace")
async def workspace(body: WorkspaceIn, request: Request) -> WorkspaceOut:
    """The client behind a workspace code, so the sign-in screen can show its name and look."""
    if not request.app.state.workspace_limit.allow(visitor.address(request)):
        raise TooManyRequests(retry_after=60)
    row = await request.app.state.resolver.find_code(body.workspace_code)
    if row is not None and row.status == "revoked":
        raise Forbidden(PAUSED)
    if row is None or row.status != "ready":
        raise NotFound("Workspace not found")
    theme, accent, ui = await _look(request.app.state.resolver, row)
    try:
        brand = brand_out(row.slug, ui, WORKSPACE_TTL, images=False)
    except ValueError:  # never fail sign-in over a logo: the generated mark instead
        brand = brand_out(row.slug, {}, WORKSPACE_TTL)
    return WorkspaceOut(client_name=row.name, theme=theme, accent=accent, brand=brand)


_USER = "select id, password_hash, status, is_system, rehearsal from app.users where "
_OWNER = "select id, password_hash, status from platform.owners where "


async def _one(conn: AsyncConnection, sql: str, **params: Any) -> Mapping[str, Any] | None:
    return (await conn.execute(text(sql), params)).mappings().one_or_none()


def _welcome(user: Mapping[str, Any], row: Client) -> bool:
    """Whether this person may sign in at all, with the right password."""
    return (
        user["status"] == "active"
        and not user["is_system"]  # the automatic user (issue 246) never signs in
        # nor a test user on a live client: Release removes them, all share one password
        and not (user["rehearsal"] and row.stage == "live")
    )


@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response) -> TokenOut:
    account = _account("client", body.workspace_code, body.email)
    _admit(request, CLIENT, account)
    resolver: Resolver = request.app.state.resolver
    row = await resolver.find_code(body.workspace_code)
    if row is not None and row.status == "revoked":
        await _off_loop(_verify, None, body.password)  # the same time as any refusal
        raise Forbidden(PAUSED)
    if row is None or row.status != "ready":
        await _off_loop(_verify, None, body.password)
        raise Unauthorized(WRONG_CLIENT)
    ctx = await resolver.context(row)
    async with ctx.db.connect() as conn:
        user = await _one(conn, _USER + "email = :e", e=body.email)
    right = await _off_loop(_verify, user and user["password_hash"], body.password)
    if user is None or not right or not _welcome(user, row):
        raise Unauthorized(WRONG_CLIENT)
    async with ctx.db.begin() as conn:
        # deactivated or given another password meanwhile: no session. `for share`: a change at
        # this moment waits, and then ends the session made here
        now = await _one(conn, _USER + "id = :id for share", id=user["id"])
        if now is None or now["password_hash"] != user["password_hash"] or not _welcome(now, row):
            raise Unauthorized(WRONG_CLIENT)
        raw = await _issue(conn, CLIENT, user["id"])
    _set_cookie(response, CLIENT, f"{row.slug}.{raw}")
    _know(request, response, CLIENT, account)
    return access_token(user["id"], "client", row.slug)


@router.post("/refresh")
async def refresh(request: Request, response: Response) -> TokenOut:
    slug, raw = _client_cookie(request)
    if slug and raw:
        _count(request.app.state.session_limit, visitor.address(request))
    ctx = await request.app.state.resolver.resolve(slug) if slug and raw else None
    rotated = None
    if ctx is not None:
        async with ctx.db.begin() as conn:
            rotated = await _rotate(conn, CLIENT, raw, released=ctx.client.stage == "live")
    if rotated is None:
        raise Unauthorized()
    _set_cookie(response, CLIENT, f"{slug}.{rotated[1]}")
    return access_token(rotated[0], "client", slug)


@router.post("/invite/accept")
async def accept_invite(body: InviteAcceptIn, request: Request, response: Response) -> TokenOut:
    """An invited person (S2-23) sets their password and is signed in. The token
    (`<slug>.<random>`, `zm_api.people`) works once, for 7 days. The Operaton mirror runs inside
    the transaction, so if it fails the invite still works. Until the client is live (issue 358) no
    invite is accepted (403), not even one made before it."""
    from zm_api.users import sync_user

    _count(request.app.state.sign_in_address_limit, visitor.address(request))
    slug, _, raw = body.token.partition(".")
    ctx = await request.app.state.resolver.resolve(slug) if slug and raw else None
    if ctx is not None and ctx.client.stage != "live":
        raise Forbidden(NOT_OPEN)  # a rehearsal (issue 358): its people are test users
    live = (
        " i.token_hash = :h and u.id = i.user_id and u.status = 'invited' and i.expires_at > now()"
    )
    user_id = found = None
    if ctx is not None:
        async with ctx.db.connect() as conn:
            found = await _one(
                conn, f"select u.email from app.invites i, app.users u where{live}", h=_sha(raw)
            )
    if ctx is not None and found is not None:
        hashed = await _off_loop(hash_password, body.password)
        async with ctx.db.begin() as conn:
            user_id = (
                await conn.execute(
                    text(
                        f"delete from app.invites i using app.users u where{live}"
                        " returning i.user_id"
                    ),
                    {"h": _sha(raw)},
                )
            ).scalar_one_or_none()
            if user_id is not None:
                await conn.execute(
                    text(
                        "update app.users set password_hash = :p, status = 'active' where id = :id"
                    ),
                    {"p": hashed, "id": user_id},
                )
                await sync_user(ctx, user_id, conn)
                refresh_raw = await _issue(conn, CLIENT, user_id)
    if ctx is None or found is None or user_id is None:
        raise NotFound("This invite link is invalid or has expired")
    _set_cookie(response, CLIENT, f"{slug}.{refresh_raw}")
    account = _account("client", ctx.client.workspace_code, found["email"])
    _know(request, response, CLIENT, account)
    return access_token(user_id, "client", slug)


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response) -> None:
    slug, raw = _client_cookie(request)
    named = bool(slug and raw)
    # past the limit nothing is looked up, and this browser is signed out all the same
    if named and not request.app.state.session_limit.allow(visitor.address(request)):
        named = False
    ctx = await request.app.state.resolver.resolve(slug) if named else None
    if ctx is not None:
        async with ctx.db.begin() as conn:
            await _revoke(conn, CLIENT, raw)
    _clear_cookie(response, CLIENT)


app_routes = client_router()


@app_routes.get("/me")
async def me(ctx: ClientCtx, uid: Viewer) -> Me:
    """The signed-in user and memberships, read on every call so level changes apply at once."""
    if isinstance(uid, Preview):
        from zm_api import preview  # it imports this module

        return preview.me(ctx.client, await preview.open_view(ctx, uid))
    async with ctx.db.connect() as conn:
        user = (
            (
                await conn.execute(
                    text(
                        "select id, email, name, status, is_client_admin, preferences"
                        " from app.users where id = :id"
                    ),
                    {"id": uid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if user is None or user["status"] != "active":
            raise Unauthorized()
        levels = await conn.execute(
            text(
                "select department, level, scope from app.memberships where user_id = :id"
                " order by department"
            ),
            {"id": uid},
        )
        memberships = [Membership(**m) for m in levels.mappings()]
        roles = await conn.execute(
            text("select role from app.role_holders where user_id = :id"), {"id": uid}
        )
        release = await releases.active_release(conn)
        pending = access_pending(
            release.workflow if release else None, memberships, list(roles.scalars())
        )
        from zm_api import tasks, team  # a call-time import: they load after this module

        leads = any(m.level >= 2 for m in memberships)
        if not leads and any(
            f.get("reassign") for f in (release.workflow if release else {}).get("flows", [])
        ):
            # with the roles of whoever they cover today, as the team list reads them
            leads = team.leads(release.workflow, await tasks.person(conn, uid))
    return Me(
        id=user["id"],
        email=user["email"],
        name=user["name"],
        is_client_admin=user["is_client_admin"],
        client=ClientInfo(slug=ctx.client.slug, name=ctx.client.name),
        memberships=memberships,
        preferences=Preferences.model_validate(user["preferences"]),
        access_pending=pending,
        leads=leads,
    )


@app_routes.put("/me/preferences")
async def set_preferences(body: PreferencesIn, ctx: ClientCtx, uid: UserId) -> Preferences:
    """Saves only the keys sent; the shell applies them after every sign-in, on any device."""
    async with ctx.db.begin() as conn:
        saved = (
            await conn.execute(
                text(
                    "update app.users set preferences = preferences || cast(:p as jsonb)"
                    " where id = :id and status = 'active' returning preferences"
                ),
                {"p": body.model_dump_json(exclude_unset=True), "id": uid},
            )
        ).scalar_one_or_none()
    if saved is None:
        raise Unauthorized()
    return Preferences.model_validate(saved)


# --- platform owners: /owner/auth/*, /owner/me ----------------------------------------------------

owner_auth = APIRouter(prefix="/owner/auth", tags=["owner"])


@owner_auth.post("/login")
async def owner_login(
    body: OwnerLoginIn, request: Request, response: Response
) -> TokenOut | SignInStep:
    account = _account("owner", body.email)
    engine = request.app.state.platform.engine()
    _count(request.app.state.sign_in_address_limit, visitor.address(request))
    try:
        _count_account(request, OWNER, account)
    except TooManyRequests as refused:
        from zm_api import owner_team  # it imports this module

        # once a window, and after the answer, which is the same for an address nobody has
        if request.app.state.limit_told.allow(account):
            refused.later = BackgroundTask(owner_team.tell_limit, engine, body.email)
        raise
    async with engine.connect() as conn:
        owner = await _one(conn, _OWNER + "email = :e", e=body.email)
    right = await _off_loop(_verify, owner and owner["password_hash"], body.password)
    if owner is None or not right or owner["status"] != "active":
        raise Unauthorized(WRONG_OWNER)
    async with engine.begin() as conn:  # as in `login`: still the same person and password
        # for update, not for share: its last sign-in is written below, and two sign-ins that both
        # share the row would wait for each other
        now = await _one(conn, _OWNER + "id = :id for update", id=owner["id"])
        if (
            now is None
            or now["status"] != "active"
            or now["password_hash"] != owner["password_hash"]
        ):
            raise Unauthorized(WRONG_OWNER)
        if settings.owner_second_step():
            from zm_api import second_step  # it imports this module

            return second_step.ask(await _one(conn, second_step.ROW, id=owner["id"]))
        raw = await _issue(conn, OWNER, owner["id"])
        await conn.execute(
            text("update platform.owners set last_sign_in_at = now() where id = :id"),
            {"id": owner["id"]},
        )
    _set_cookie(response, OWNER, raw)
    _know(request, response, OWNER, account)
    return access_token(owner["id"], "owner")


@owner_auth.post("/refresh")
async def owner_refresh(request: Request, response: Response) -> TokenOut:
    raw = request.cookies.get(OWNER.cookie)
    rotated = None
    if raw:
        async with request.app.state.platform.engine().begin() as conn:
            # the account before its tokens, as every change of it (issue 727): a sign-out at the
            # same moment then ends the token made here too, and neither waits for the other
            await conn.execute(
                text(
                    "select 1 from platform.owners where id = (select owner_id from"
                    " platform.owner_refresh_tokens where token_hash = :h) for update"
                ),
                {"h": _sha(raw)},
            )
            rotated = await _rotate(conn, OWNER, raw)
            if rotated is not None and settings.owner_second_step():
                # a session from before the second step: its owner signs in again, and sets one up
                has = await _one(
                    conn,
                    "select 1 from platform.owners where id = :id and step_secret is not null",
                    id=rotated[0],
                )
                if has is None:
                    await _revoke(conn, OWNER, rotated[1])
                    rotated = None
    if rotated is None:
        raise Unauthorized()
    _set_cookie(response, OWNER, rotated[1])
    return access_token(rotated[0], "owner")


@owner_auth.post("/logout", status_code=204)
async def owner_logout(request: Request, response: Response) -> None:
    raw = request.cookies.get(OWNER.cookie)
    if raw:
        async with request.app.state.platform.engine().begin() as conn:
            await _revoke(conn, OWNER, raw)
    _clear_cookie(response, OWNER)


owner_routes = owner_router()


@owner_routes.get("/me")
async def owner_me(owner: OwnerCtx, request: Request) -> OwnerMe:
    async with request.app.state.platform.engine().connect() as conn:
        row = (
            (
                await conn.execute(
                    text("select id, email, name, status from platform.owners where id = :id"),
                    {"id": owner.owner_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None or row["status"] != "active":
        raise Unauthorized()
    return OwnerMe(id=row["id"], email=row["email"], name=row["name"])
