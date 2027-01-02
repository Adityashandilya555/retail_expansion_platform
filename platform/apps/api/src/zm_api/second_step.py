"""The second step of an owner's sign-in (issue 727): a six-digit code from an authenticator app
(TOTP, RFC 6238), or one of ten recovery codes, each of which works once.

- **No session without it.** The right password answers a ticket, good for ten minutes and for that
  password only; the code then makes the session. An owner who has no second step sets one up there
  and then, so nobody is locked out on the day this goes live. A session from before ends at its
  next refresh, and its owner signs in again.
- **Asked again** before a client is deleted or released and before a password is shown
  (`Confirmed`, the header `X-Owner-Code`).
- **A code works once** (`step_last`), also for two requests at the same moment. Ten tries in a
  quarter of an hour, then a wait.
- **A lost phone:** a recovery code signs in and lets a new phone be set up; with none left, a
  colleague takes the second step off on Our team, and the owner hears of it by mail.

`OWNER_SECOND_STEP=off` leaves it out, for a laptop and for tests. On Railway it is always on.
"""

import base64
import hashlib
import hmac
import logging
import secrets as random
import struct
import time
from collections.abc import Mapping
from typing import Annotated, Any
from urllib.parse import quote, urlencode
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import auth, secrets, settings
from zm_api.context import OwnerCtx, owner_router
from zm_api.errors import Conflict, Forbidden, Unauthorized

log = logging.getLogger("zm_api.second_step")

PERIOD, DIGITS = 30, 6
LATE = 1
"""A code of the period before or after counts too: clocks differ, and people type."""
TICKET = 10 * 60
RECOVERY = 10
NEEDED = "code_needed"
HEADER = "X-Owner-Code"
WRONG = "That code isn't right. Each one works once: wait for the next"
OLD = "This took too long. Sign in again"


def code_at(secret: bytes, step: int) -> str:
    """The code of one period (RFC 4226, section 5.3)."""
    mac = hmac.digest(secret, struct.pack(">Q", step), "sha1")
    at = mac[-1] & 15
    number = struct.unpack(">I", mac[at : at + 4])[0] & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def step_of(secret: bytes, code: str, now: float) -> int | None:
    """The period `code` belongs to, if it is near enough; every one of them is compared."""
    found = None
    at = int(now) // PERIOD
    for step in range(at - LATE, at + LATE + 1):
        if hmac.compare_digest(code_at(secret, step), code):
            found = step
    return found


def _plain(code: str) -> str:
    """As it is kept: no spaces or dashes, whatever the case."""
    return "".join(c for c in code.lower() if c.isascii() and c.isalnum())


def _hash(owner: UUID, code: str) -> str:
    return hashlib.sha256(f"{owner}:{_plain(code)}".encode()).hexdigest()


class CodeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket: str = Field(min_length=1, max_length=4000)
    code: str = Field(min_length=6, max_length=40)


class SignedIn(auth.TokenOut):
    recovery_codes: list[str] = []
    """Only after a setup, and only in this answer."""


class StepState(BaseModel):
    on: bool
    """False only where the second step is left out (a laptop)."""
    recovery_codes: int
    """How many are left."""


class RecoveryOut(BaseModel):
    recovery_codes: list[str]


class AgainIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=6, max_length=40)


ROW = (
    "select id, email::text as email, name, status, password_hash, step_secret"
    " from platform.owners where id = :id"
)


def _fingerprint(password_hash: Any) -> str:
    """Ties a ticket to the password it was given for: a new one makes it worthless."""
    return hashlib.sha256(str(password_hash).encode()).hexdigest()[:16]


def _phone(sealed: bytes | None) -> str | None:
    """Which authenticator an account has now, without what it holds."""
    return None if sealed is None else hashlib.sha256(_secret(sealed)).hexdigest()[:16]


def _secret(sealed: bytes) -> bytes:
    return base64.b32decode(secrets.unseal(bytes(sealed))["secret"])


def ask(owner: Any, *, again: bool = False) -> auth.SignInStep:
    """The ticket for an owner (their row) whose password was right. `again`: a new phone is set
    up, though there is a second step."""
    setup = again or owner["step_secret"] is None
    claims: dict[str, Any] = {
        "kind": "owner_step",
        "sub": str(owner["id"]),
        "pw": _fingerprint(owner["password_hash"]),
        "exp": int(time.time()) + TICKET,
    }
    if not setup:
        return auth.SignInStep(
            step="code", ticket=jwt.encode(claims, settings.jwt_secret(), "HS256")
        )
    secret = base64.b32encode(random.token_bytes(20)).decode()
    claims["new"] = secrets.seal({"secret": secret}).decode()
    # the phone this takes the place of: once there is another, the ticket is worthless
    claims["had"] = _phone(owner["step_secret"])
    label = quote(f"Z-Matrix:{owner['email']}")
    query = urlencode({"secret": secret, "issuer": "Z-Matrix"})
    return auth.SignInStep(
        step="setup",
        ticket=jwt.encode(claims, settings.jwt_secret(), "HS256"),
        secret=secret,
        link=f"otpauth://totp/{label}?{query}",
    )


async def _spend(
    conn: AsyncConnection, owner: UUID, sealed: bytes, code: str, *, recovery: bool = True
) -> bool:
    """Whether `code` is right, and it is used up by that."""
    plain = _plain(code)
    if len(plain) == DIGITS and plain.isdigit():
        step = step_of(_secret(sealed), plain, time.time())
        if step is None:
            return False
        used = await conn.execute(
            text(
                "update platform.owners set step_last = :s where id = :o and step_last < :s"
                " returning id"
            ),
            {"s": step, "o": owner},
        )
        return used.first() is not None
    if not recovery:
        return False
    used = await conn.execute(
        text(
            "delete from platform.owner_recovery_codes where owner_id = :o and code_hash = :h"
            " returning owner_id"
        ),
        {"o": owner, "h": _hash(owner, code)},
    )
    return used.first() is not None


async def _new_recovery(conn: AsyncConnection, owner: UUID) -> list[str]:
    await conn.execute(
        text("delete from platform.owner_recovery_codes where owner_id = :o"), {"o": owner}
    )
    raw = [base64.b32encode(random.token_bytes(10)).decode().lower() for _ in range(RECOVERY)]
    codes = ["-".join(c[i : i + 4] for i in range(0, 16, 4)) for c in raw]
    await conn.execute(
        text("insert into platform.owner_recovery_codes (owner_id, code_hash) values (:o, :h)"),
        [{"o": owner, "h": _hash(owner, c)} for c in codes],
    )
    return codes


public = APIRouter(prefix="/owner/auth", tags=["owner"])


@public.post("/code")
async def give_code(body: CodeIn, request: Request, response: Response) -> SignedIn:
    """The second step: the code for the ticket the password answered. After a setup the answer has
    the recovery codes, once."""
    try:
        claims = jwt.decode(
            body.ticket, settings.jwt_secret(), algorithms=["HS256"],
            options={"require": ["exp", "sub"]},
        )  # fmt: skip
        owner_id = UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError):
        raise Unauthorized(OLD) from None
    if claims.get("kind") != "owner_step":
        raise Unauthorized(OLD)
    auth._count(request.app.state.code_limit, str(owner_id))
    codes: list[str] = []
    async with request.app.state.platform.engine().begin() as conn:
        owner = await auth._one(conn, ROW + " for update", id=owner_id)
        if (
            owner is None
            or owner["status"] != "active"
            or _fingerprint(owner["password_hash"]) != claims["pw"]
        ):
            raise Unauthorized(OLD)
        if sealed := claims.get("new"):
            # set up meanwhile, in another tab or by someone else: this ticket is too late
            if _phone(owner["step_secret"]) != claims["had"]:
                raise Unauthorized(OLD)
            fresh = await conn.execute(
                text(
                    "update platform.owners set step_secret = :s, step_last = 0 where id = :o"
                    " returning id"
                ),
                {"s": sealed.encode(), "o": owner_id},
            )
            assert fresh.first() is not None
            right = await _spend(conn, owner_id, sealed.encode(), body.code, recovery=False)
            if right:
                from zm_api import owner_team  # it imports this module

                codes = await _new_recovery(conn, owner_id)
                await owner_team.end_sessions(conn, owner_id)
                await owner_team.mail(conn, owner_id, "second_step_set")
        else:
            had = owner["step_secret"]
            right = had is not None and await _spend(conn, owner_id, had, body.code)
        if not right:  # what was written above goes with the transaction
            raise Forbidden(WRONG, code="wrong_code")
        raw = await auth._issue(conn, auth.OWNER, owner_id)
        await conn.execute(
            text("update platform.owners set last_sign_in_at = now() where id = :o"),
            {"o": owner_id},
        )
    auth._set_cookie(response, auth.OWNER, raw)
    auth._know(request, response, auth.OWNER, auth._account("owner", owner["email"]))
    response.headers["Cache-Control"] = "no-store"
    made = auth.access_token(owner_id, "owner")
    return SignedIn(**made.model_dump(), recovery_codes=codes)


async def confirmed(
    request: Request,
    owner: OwnerCtx,
    x_owner_code: Annotated[str | None, Header(alias=HEADER, max_length=40)] = None,
) -> None:
    """The code again, before something that can't be undone or shows a password: 403 `code_needed`
    without one."""
    if not settings.owner_second_step():
        return
    if not x_owner_code:
        raise Forbidden("Give the code from your authenticator app", code=NEEDED)
    await check(request, owner.owner_id, x_owner_code)


async def check(request: Request, owner_id: UUID, code: str) -> None:
    async with request.app.state.platform.engine().begin() as conn:
        await _checked(conn, request, owner_id, code)


async def _checked(
    conn: AsyncConnection, request: Request, owner_id: UUID, code: str
) -> Mapping[str, Any]:
    """The owner's row as it was when the code was right, locked: a colleague who turns their
    second step off at this moment does it before, and the code is wrong, or after, and what this
    gave is worthless."""
    auth._count(request.app.state.code_limit, str(owner_id))
    owner = await auth._one(conn, ROW + " for update", id=owner_id)
    if (
        owner is None
        or not owner["step_secret"]
        or not await _spend(conn, owner_id, owner["step_secret"], code)
    ):
        raise Forbidden(WRONG, code=NEEDED)
    return owner


Confirmed = Depends(confirmed)

routes = owner_router()


@routes.get("/me/second-step")
async def my_second_step(owner: OwnerCtx, request: Request) -> StepState:
    async with request.app.state.platform.engine().connect() as conn:
        left = await conn.execute(
            text("select count(*) from platform.owner_recovery_codes where owner_id = :o"),
            {"o": owner.owner_id},
        )
        return StepState(on=settings.owner_second_step(), recovery_codes=left.scalar_one())


@routes.post("/me/recovery-codes")
async def new_recovery_codes(
    body: AgainIn, owner: OwnerCtx, request: Request, response: Response
) -> RecoveryOut:
    """Ten new ones in place of those left."""
    response.headers["Cache-Control"] = "no-store"
    async with request.app.state.platform.engine().begin() as conn:
        await _checked(conn, request, owner.owner_id, body.code)
        return RecoveryOut(recovery_codes=await _new_recovery(conn, owner.owner_id))


@routes.post("/me/second-step")
async def another_phone(
    body: AgainIn, owner: OwnerCtx, request: Request, response: Response
) -> auth.SignInStep:
    """A new authenticator in place of the one they have, whose code (or a recovery code) is asked
    for first. Nothing changes until `/owner/auth/code` gets the new one's code."""
    response.headers["Cache-Control"] = "no-store"
    async with request.app.state.platform.engine().begin() as conn:
        # the ticket names the phone whose code this was: reset since, it opens nothing
        return ask(await _checked(conn, request, owner.owner_id, body.code), again=True)


@routes.post("/team/{owner_id}/second-step/off", status_code=204, dependencies=[Confirmed])
async def clear_second_step(owner_id: UUID, owner: OwnerCtx, request: Request) -> None:
    """For a colleague who lost their phone and their recovery codes: they set up a new one at
    their next sign-in, which their password still opens. They are told by mail who did it."""
    from zm_api import owner_team  # it imports this module

    if owner_id == owner.owner_id:
        raise Conflict("Set up your own new phone under your name")
    async with request.app.state.platform.engine().begin() as conn:
        await owner_team._status(conn, owner_id)
        await conn.execute(
            text("update platform.owners set step_secret = null, step_last = 0 where id = :o"),
            {"o": owner_id},
        )
        await conn.execute(
            text("delete from platform.owner_recovery_codes where owner_id = :o"), {"o": owner_id}
        )
        await owner_team.end_sessions(conn, owner_id)
        by = await auth._one(conn, ROW, id=owner.owner_id)
        await owner_team.mail(conn, owner_id, "second_step_off", by=by and by["name"])
    log.info("second step off", extra={"owner": str(owner.owner_id), "of": str(owner_id)})
