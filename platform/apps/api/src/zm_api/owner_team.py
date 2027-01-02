"""Our own accounts (issue 727): who of us has one, an invite by a link, switching one off, signing
out everywhere, and one's own password.

- Switched off, signed out or given a new password, an account's sign-ins end at the next request:
  `context.owner_active` refuses a token made before `sessions_from` (issue 679). Switched off, its
  assistants' tokens and sign-ins end too, and don't come back with it.
- The last active owner can't be switched off, nor by two owners switching each other off at once.
- A link works once and is answered once: only its hash is kept. One somebody made for a colleague
  says so in the mail that follows its use.
- Nobody hears from here whether an address has an account.

Mail waits in `platform.owner_mail` for the worker (`zm_worker.owner_mail`).
"""

import json
import logging
import secrets as random
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import auth, second_step, secrets, settings, visitor
from zm_api.context import OwnerCtx, owner_router
from zm_api.errors import Conflict, NotFound, ServiceUnavailable, Unauthorized, UnprocessableContent

log = logging.getLogger("zm_api.owner_team")

INVITE_DAYS, PASSWORD_MINUTES = 7, 60
LAST = "This is the last active account: switch another one on first"
GONE = "This link was used, replaced or is too old. Ask for a new one"
Password = Annotated[str, Field(min_length=12, max_length=256)]


class TeamOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: UUID
    email: str
    name: str
    status: Literal["active", "invited", "suspended"]
    last_sign_in_at: datetime | None
    """Null: not since this is kept (January 2027), or never."""
    sessions: int
    """Browsers that are signed in."""
    assistants: int
    """Live tokens and signed-in assistants."""
    second_step: bool
    """Their sign-in asks for a code: false until they set it up, at their next sign-in."""
    you: bool


class NewOwnerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    ]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class LinkOut(BaseModel):
    url: str
    """Shown only in this answer: only its hash is kept."""
    expires_at: datetime


class OwnPasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current: str = Field(min_length=1, max_length=256)
    password: Password


class ForgotOwnerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)


class OwnerLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=200)
    password: Password


async def mail(
    conn: AsyncConnection, owner: UUID, kind: str, *, token: str | None = None, **detail: Any
) -> None:
    """A mail for the worker to send to this owner."""
    await conn.execute(
        text(
            "insert into platform.owner_mail (owner_id, kind, sealed, detail)"
            " values (:o, :k, :s, cast(:d as jsonb))"
        ),
        {
            "o": owner,
            "k": kind,
            "s": None if token is None else secrets.seal({"token": token}),
            "d": json.dumps(detail),
        },
    )


async def end_sessions(conn: AsyncConnection, owner: UUID, *, assistants: bool = False) -> None:
    """Every sign-in of the owner ends at its next request; with `assistants`, theirs as well."""
    who = {"o": owner, "at": datetime.now(UTC)}
    await conn.execute(text("update platform.owners set sessions_from = :at where id = :o"), who)
    tables = ["owner_refresh_tokens"]
    tables += ["owner_tokens", "mcp_oauth_grants"] if assistants else []
    for table in tables:  # constants
        await conn.execute(
            text(
                f"update platform.{table} set revoked_at = now()"
                " where owner_id = :o and revoked_at is null"
            ),
            {"o": owner},
        )


async def _link(
    conn: AsyncConnection, owner: UUID, kind: Literal["invite", "password"], by: UUID | None
) -> tuple[str, datetime]:
    """A new link's token, in place of any they had."""
    raw = random.token_urlsafe(32)
    age = timedelta(days=INVITE_DAYS) if kind == "invite" else timedelta(minutes=PASSWORD_MINUTES)
    until = datetime.now(UTC) + age
    await conn.execute(
        text(
            "insert into platform.owner_links (owner_id, kind, token_hash, made_by, expires_at)"
            " values (:o, :k, :h, :by, :until) on conflict (owner_id) do update"
            " set kind = excluded.kind, token_hash = excluded.token_hash,"
            " made_by = excluded.made_by, created_at = now(), expires_at = excluded.expires_at"
        ),
        {"o": owner, "k": kind, "h": auth._sha(raw), "by": by, "until": until},
    )
    return raw, until


def page(raw: str) -> str:
    """Where a link opens. Its token is after the `#`, which a browser sends to no server."""
    base = settings.console_base_url()
    if base is None:
        raise ServiceUnavailable("The console's address isn't set (CONSOLE_BASE_URL)")
    return f"{base.rstrip('/')}/welcome#{raw}"


async def _status(conn: AsyncConnection, owner: UUID) -> str:
    found = await conn.execute(
        text("select status from platform.owners where id = :o for update"), {"o": owner}
    )
    status = found.scalar_one_or_none()
    if status is None:
        raise NotFound("No such account")
    return str(status)


# --- the team: /owner/team ------------------------------------------------------------------------

routes = owner_router()


@routes.get("/team")
async def list_team(owner: OwnerCtx, request: Request) -> list[TeamOut]:
    """Every owner account, switched off ones too."""
    async with request.app.state.platform.engine().connect() as conn:
        rows = await conn.execute(
            text(
                "select o.id, o.email::text as email, o.name, o.status, o.last_sign_in_at,"
                " (select count(distinct r.family) from platform.owner_refresh_tokens r"
                "  where r.owner_id = o.id and r.revoked_at is null and r.expires_at > now())"
                "  as sessions,"
                " (select count(*) from platform.owner_tokens t"
                "  where t.owner_id = o.id and t.revoked_at is null)"
                " + (select count(*) from platform.mcp_oauth_grants g"
                "  where g.owner_id = o.id and g.revoked_at is null) as assistants,"
                " o.step_secret is not null as second_step, o.id = :me as you"
                " from platform.owners o"
                " order by o.status <> 'active', o.name, o.id"
            ),
            {"me": owner.owner_id},
        )
        return [TeamOut(**r) for r in rows.mappings()]


@routes.post("/team", status_code=201, dependencies=[second_step.Confirmed])
async def invite_owner(
    body: NewOwnerIn, owner: OwnerCtx, request: Request, response: Response
) -> LinkOut:
    """A colleague's account, which opens once they set a password by the link. 409 for an address
    that has one."""
    response.headers["Cache-Control"] = "no-store"
    page("")  # before anything is stored
    async with request.app.state.platform.engine().begin() as conn:
        made = await conn.execute(
            text(
                "insert into platform.owners (email, name, status) values (:e, :n, 'invited')"
                " on conflict (email) do nothing returning id"
            ),
            {"e": body.email, "n": body.name},
        )
        new = made.scalar_one_or_none()
        if new is None:
            raise Conflict("Someone here already has this email address")
        raw, until = await _link(conn, new, "invite", owner.owner_id)
    log.info("owner invited", extra={"owner": str(owner.owner_id), "invited": str(new)})
    return LinkOut(url=page(raw), expires_at=until)


@routes.post("/team/{owner_id}/link", status_code=201, dependencies=[second_step.Confirmed])
async def owner_link(
    owner_id: UUID, owner: OwnerCtx, request: Request, response: Response
) -> LinkOut:
    """A new link for a colleague: to join, or to set a new password when they can't get their
    mail. Their password stays until the link is used, and then they are told who made it."""
    response.headers["Cache-Control"] = "no-store"
    async with request.app.state.platform.engine().begin() as conn:
        status = await _status(conn, owner_id)
        if status == "suspended":
            raise Conflict("This account is switched off: switch it on first")
        if owner_id == owner.owner_id:
            raise Conflict("Change your own password with the one you have")
        kind: Literal["invite", "password"] = "invite" if status == "invited" else "password"
        raw, until = await _link(conn, owner_id, kind, owner.owner_id)
    log.info("owner link made", extra={"owner": str(owner.owner_id), "for": str(owner_id)})
    return LinkOut(url=page(raw), expires_at=until)


@routes.post("/team/{owner_id}/off", status_code=204)
async def switch_off(owner_id: UUID, owner: OwnerCtx, request: Request) -> None:
    """Ends everything of the account at once; what it did keeps its name. 409 for the last active
    one. An invite not taken is off as well: its link stops working."""
    async with request.app.state.platform.engine().begin() as conn:
        # all of them locked in one order: two owners switching each other off go one by one
        found = await conn.execute(
            text("select id from platform.owners where status = 'active' order by id for update")
        )
        active = set(found.scalars())
        if owner.owner_id not in active:  # switched off a moment ago
            raise Conflict("Your own account was switched off")
        await _status(conn, owner_id)
        if active <= {owner_id}:
            raise Conflict(LAST)
        await conn.execute(
            text("update platform.owners set status = 'suspended' where id = :o"), {"o": owner_id}
        )
        await conn.execute(
            text("delete from platform.owner_links where owner_id = :o"), {"o": owner_id}
        )
        await end_sessions(conn, owner_id, assistants=True)
    log.info("owner switched off", extra={"owner": str(owner.owner_id), "off": str(owner_id)})


@routes.post("/team/{owner_id}/on", status_code=204)
async def switch_on(owner_id: UUID, owner: OwnerCtx, request: Request) -> None:
    """The account again, with the password it had; one that never had any is invited again."""
    async with request.app.state.platform.engine().begin() as conn:
        if await _status(conn, owner_id) == "suspended":
            await conn.execute(
                text(
                    "update platform.owners set status ="
                    " case when password_hash is null then 'invited' else 'active' end"
                    " where id = :o"
                ),
                {"o": owner_id},
            )
    log.info("owner switched on", extra={"owner": str(owner.owner_id), "on": str(owner_id)})


@routes.post("/team/{owner_id}/sign-out", status_code=204)
async def sign_out_everywhere(owner_id: UUID, owner: OwnerCtx, request: Request) -> None:
    """Every browser the account is signed in with; its assistants stay, each on its own page."""
    async with request.app.state.platform.engine().begin() as conn:
        await _status(conn, owner_id)
        await end_sessions(conn, owner_id)
    log.info("owner signed out", extra={"owner": str(owner.owner_id), "of": str(owner_id)})


@routes.post("/me/password")
async def change_own_password(
    body: OwnPasswordIn, owner: OwnerCtx, request: Request, response: Response
) -> auth.TokenOut:
    """A new password for the one they have. Every other browser is signed out."""
    account = f"own password {owner.owner_id}"
    auth._count(request.app.state.sign_in_limit, account)
    engine = request.app.state.platform.engine()
    async with engine.connect() as conn:
        had = await auth._one(conn, auth._OWNER + "id = :id", id=owner.owner_id)
    if not await auth._off_loop(auth._verify, had and had["password_hash"], body.current):
        raise UnprocessableContent("That isn't your current password")
    hashed = await auth._off_loop(auth.hash_password, body.password)
    async with engine.begin() as conn:
        now = await auth._one(conn, auth._OWNER + "id = :id for update", id=owner.owner_id)
        if now is None or now["status"] != "active":  # switched off while it was hashed
            raise Unauthorized()
        if had is None or now["password_hash"] != had["password_hash"]:
            raise Conflict("Your password was changed meanwhile. Sign in again")
        raw = await _set(conn, owner.owner_id, hashed, None)
    auth._set_cookie(response, auth.OWNER, raw)
    return auth.access_token(owner.owner_id, "owner")


async def _set(conn: AsyncConnection, owner: UUID, hashed: str, by: str | None) -> str:
    """The password set, every other session ended and the owner told; a session for this browser.
    `by`: the colleague whose link it was."""
    await conn.execute(
        text(
            "update platform.owners set password_hash = :h, status = 'active',"
            " last_sign_in_at = now() where id = :o"
        ),
        {"h": hashed, "o": owner},
    )
    await conn.execute(text("delete from platform.owner_links where owner_id = :o"), {"o": owner})
    await end_sessions(conn, owner)
    await mail(conn, owner, "password_changed", by=by)
    return await auth._issue(conn, auth.OWNER, owner)


# --- without a sign-in: /owner/auth ---------------------------------------------------------------

public = APIRouter(prefix="/owner/auth", tags=["owner"])


@public.post("/forgot", status_code=202)
async def forgot_owner_password(
    body: ForgotOwnerIn, request: Request, later: BackgroundTasks
) -> None:
    """Mails a link to the address if an active owner has it. The answer never says whether one
    does, and the looking up comes after it."""
    auth._count(request.app.state.sign_in_address_limit, visitor.address(request))
    account = auth._account("owner", body.email)
    if request.app.state.forgot_limit.allow(account):
        later.add_task(_forgot, request.app.state.platform.engine(), body.email)


async def _forgot(engine: Any, email: str) -> None:
    try:
        async with engine.begin() as conn:
            found = await auth._one(
                conn, auth._OWNER + "email = :e and status = 'active' for update", e=email
            )
            if found is not None:
                raw, _ = await _link(conn, found["id"], "password", None)
                await mail(conn, found["id"], "password_link", token=raw)
    except Exception:  # answered already
        log.exception("couldn't make an owner's password link")


@public.post("/link")
async def take_link(
    body: OwnerLinkIn, request: Request, response: Response
) -> auth.TokenOut | auth.SignInStep:
    """Sets a password by an invite or a password link, once. The link stands for the password, and
    not for the second step: that is asked for next."""
    auth._count(request.app.state.sign_in_address_limit, visitor.address(request))
    live = (
        "select l.owner_id, l.kind, b.name as by from platform.owner_links l"
        " join platform.owners o on o.id = l.owner_id"
        " left join platform.owners b on b.id = l.made_by"
        " where l.token_hash = :h and l.expires_at > now() and o.status <> 'suspended'"
    )
    engine = request.app.state.platform.engine()
    async with engine.connect() as conn:
        found = await auth._one(conn, live, h=auth._sha(body.token))
    if found is None:
        raise NotFound(GONE)
    hashed = await auth._off_loop(auth.hash_password, body.password)
    async with engine.begin() as conn:
        # the account first, as every other change of it: then the link is still the same one
        await _status(conn, found["owner_id"])
        link = await auth._one(conn, live, h=auth._sha(body.token))
        if link is None:
            raise NotFound(GONE)
        raw = await _set(conn, link["owner_id"], hashed, link["by"])
        if settings.owner_second_step():
            await auth._revoke(conn, auth.OWNER, raw)
            return second_step.ask(await auth._one(conn, second_step.ROW, id=link["owner_id"]))
    auth._set_cookie(response, auth.OWNER, raw)
    return auth.access_token(link["owner_id"], "owner")


async def tell_limit(engine: Any, email: str) -> None:
    """The owner whose sign-ins are used up hears of it by mail (issue 727). Whatever goes wrong
    here, the answer is the same 429."""
    try:
        async with engine.begin() as conn:
            found = await auth._one(conn, auth._OWNER + "email = :e and status = 'active'", e=email)
            if found is not None:
                await mail(conn, found["id"], "sign_in_limit")
    except Exception:
        log.exception("couldn't tell an owner about their sign-ins")
