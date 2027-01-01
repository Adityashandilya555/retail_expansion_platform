"""People management (S2-23): the owner invites a client's admin; the client admin invites people,
sets their department levels and deactivates them. They can't change the flow, forms or UI.

- An invite is a one-time token `<client slug>.<random>` valid for 7 days. Only the random part's
  sha256 is kept; the whole token is sealed (`zm_api.secrets`) until the worker has emailed
  `CLIENT_APP_BASE_URL/invite/<token>` (`zm_worker.invites`). `POST /auth/invite/accept`
  (`zm_api.auth`) sets the password and makes the person `active`.
- The inviter gets the link once, always (#169): the response that creates or renews an invite
  carries `invite_path` with `Cache-Control: no-store`, so it works without email. No GET answers
  it, and the request log records route templates only. Inviting again kills the old link, so
  only the owner may (re-)invite a client admin; the client admin's route answers 403.
- Memberships may only name departments and levels of the active release's org (else 422),
  except one the person already holds, sent back unchanged (issue 333): a retired membership
  doesn't block reassigning them, and dropping it is a change like any other.
  Every change is mirrored into the client's Operaton at once (`users.sync_user`), and retried by
  the reconciler if that fails; requests read memberships from the database, so a new level
  applies on the person's next request.
- Someone active who forgot their password (issue 711) gets a link the same way, one per person:
  `/password/<token>`, accepted by the same route. They ask for it themselves (1 hour), or a client
  admin makes it (24 hours; the owner does for a client admin). They choose the password: nobody
  else can, and `password_set` says when they last did, and through whose link.
- Deactivating revokes the person's refresh tokens, deletes their link and drops their Operaton
  groups. The client's last active client admin can't be deactivated.
- A membership whose department or level the live release lacks is `retired` (a release dropped
  it without an org move, issue 332); someone with no live membership is `unassigned` ("Needs a
  department"), and `moved_in` names the last release whose org moves moved them.
"""

import logging
import secrets as token_bytes
from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, delegation, org_moves, outbox, releases, secrets
from zm_api.auth import Membership, _revoke_all, _sha, hash_password
from zm_api.context import (
    ClientContext,
    ClientCtx,
    OwnerCtx,
    Resolver,
    UserId,
    client_context,
    client_router,
    owner_router,
)
from zm_api.errors import (
    Conflict,
    FieldError,
    Forbidden,
    NotFound,
    ServiceUnavailable,
    UnprocessableContent,
)
from zm_api.registry import Client, get_client
from zm_api.users import sync_user
from zm_schema import approvals as policy
from zm_schema.models import Department, Region, Role, SeesRegion

_log = logging.getLogger("zm_api.people")

Status = Literal["invited", "active", "deactivated"]
TEST_PASSWORD = "rehearsal_password"
"""The key of the test password (issue 358) in a client's sealed secrets."""
Email = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class InviteIn(BaseModel):
    email: Email
    name: Name


class UserIn(InviteIn):
    memberships: list[Membership] | None = None
    """Leave out to keep a pending invitee's memberships (none for someone new)."""


class UserPatch(BaseModel):
    memberships: list[Membership] | None = None
    """Replaces every membership; leave out to keep them."""
    roles: list[str] | None = None
    """Replaces the roles held (keys of the active release's `org.roles`); leave out to keep."""
    role_regions: dict[str, str] | None = None
    """Role key → the region (a key of `org.regions`) the person holds it for (issue 510):
    only for a role that sees by region, which they hold (or get in `roles`). Replaces every
    role's region; leave out to keep them."""
    reports_to: UUID | None = None
    """Issue 256: the person's reporting manager; null clears it, leave out to keep."""
    status: Literal["active", "deactivated"] | None = None
    open_steps: Literal["group"] | UUID | None = None
    """Deactivating: where the person's open steps go, back to their group (`group`, the default)
    or to this person."""
    """`active` reactivates (an invitee who never accepted goes back to `invited`)."""


class MembershipOut(Membership):
    model_config = ConfigDict(use_attribute_docstrings=True)

    retired: bool = False
    """The live release has no such department or level (issue 332): the person keeps its groups,
    but it needs replacing."""


class PasswordSet(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    at: datetime
    link_from: str | None
    """Who made the link, a client admin's name or `Z-Matrix`; null: they asked for it."""


class UserOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: UUID
    email: str
    name: str
    status: Status
    is_client_admin: bool
    memberships: list[MembershipOut]
    roles: list[str]
    role_regions: dict[str, str] = {}
    """Role key → the region they hold it for (issue 510); a role held for no region isn't in it."""
    reports_to: UUID | None = None
    """Issue 256: their reporting manager, or null."""
    created_at: datetime
    rehearsal: bool = False
    """issue 358: added while the client was a rehearsal: signs in with its test password."""
    unassigned: bool = False
    """Issue 332: a release is live and none of their memberships is in it ("Needs a
    department")."""
    moved_in: int | None = None
    """Issue 332: the last release whose org moves moved them ("Moved by release vN"), or null."""
    password_set: PasswordSet | None = None
    """Issue 711: the last time they chose a new password through a link, or null."""
    returned_steps: int = 0
    """Issue 504: in the answer to a deactivation that names who gets their open steps: how many
    went back to their group instead, because separation of duties keeps that person from them."""


class InviteOut(UserOut):
    """The person and their new link (an invite, or a password link), answered once, to whoever made
    it only."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    invite_path: str | None
    """`/invite/<token>` on the client app, or `/password/<token>` for someone active (issue 711).
    It works once; a new one kills it. Null for a rehearsal user (issue 358), who signs in with the
    client's test password at once."""
    invite_expires_at: datetime | None
    emailed: bool | None
    """The worker emails them the link too (issue 472). False while email isn't set up: the
    inviter hands the link over. Null until the worker's first pass over this client has said
    whether it is."""


NO_STORE: dict[int | str, dict[str, Any]] = {
    201: {"headers": {"Cache-Control": {"description": "`no-store`: the body holds the link."}}}
}


US = "Z-Matrix"
"""Who made a link, when a platform owner did: they aren't in `app.users`."""

_USERS = (
    "select u.id, u.email, u.name, u.status, u.is_client_admin, u.created_at, u.reports_to,"
    " u.rehearsal,"
    " coalesce(jsonb_agg(jsonb_build_object('department', m.department, 'level', m.level,"
    " 'scope', m.scope, 'region', m.region) order by m.department)"
    " filter (where m.user_id is not null), '[]')"
    " as memberships, coalesce((select array_agg(h.role order by h.role) from app.role_holders h"
    " where h.user_id = u.id), '{}') as roles,"
    " coalesce((select jsonb_object_agg(h.role, h.region) from app.role_holders h"
    " where h.user_id = u.id and h.region is not null), '{}') as role_regions,"
    " (select jsonb_build_object('at', c.at, 'link_from', case when c.link_by is not null"
    f" then coalesce(b.name, '{US}') end)"
    " from app.password_changes c left join app.users b on b.id = c.link_by"
    " where c.user_id = u.id order by c.at desc limit 1) as password_set"
    " from app.users u left join app.memberships m on m.user_id = u.id"
)


async def _users(conn: AsyncConnection, where: str, **params: object) -> list[UserOut]:
    """`where` is one of this module's constant conditions, never input."""
    rows = await conn.execute(
        text(f"{_USERS} where {where} and not u.is_system group by u.id order by u.name"), params
    )
    found = [UserOut(**r) for r in rows.mappings()]
    if not found:
        return []
    release = await releases.active_release(conn)
    return placed(found, release.workflow if release else None, await org_moves.history(conn))


def placed(people: list[UserOut], workflow: Any, moved: dict[UUID, int]) -> list[UserOut]:
    """`people` with `retired`, `unassigned` and `moved_in` read against the live release's org
    (`workflow`; none before the first publish: nothing is retired)."""
    ladders = (
        {d["key"]: {lv["n"] for lv in d["levels"]} for d in workflow["org"]["departments"]}
        if workflow
        else None
    )
    out = []
    for person in people:
        ms = [
            m.model_copy(
                update={
                    "retired": ladders is not None and m.level not in ladders.get(m.department, ())
                }
            )
            for m in person.memberships
        ]
        unassigned = ladders is not None and not any(not m.retired for m in ms)
        out.append(
            person.model_copy(
                update={
                    "memberships": ms,
                    "unassigned": unassigned,
                    "moved_in": moved.get(person.id),
                }
            )
        )
    return out


async def _user(ctx: ClientContext, user_id: UUID) -> UserOut:
    async with ctx.db.connect() as conn:
        found = await _users(conn, "u.id = :id", id=user_id)
    if not found:
        raise NotFound("No such person")
    return found[0]


async def departments(conn: AsyncConnection) -> list[Department]:
    """The active release's departments; none before the first publish."""
    release = await releases.active_release(conn)
    org = release.workflow["org"]["departments"] if release else []
    return [Department.model_validate(d) for d in org]


def membership_errors(
    org: list[Department],
    memberships: list[Membership],
    regions: list[Region] | None = None,
    held: list[Membership] | None = None,
) -> list[FieldError]:
    """Why each membership can't be saved. A new or changed one must name a department, level
    and region of the live release; one the person already holds (`held`) may come back
    unchanged even when the release retired it (issue 333), so their row saves with it on."""
    levels = {d.key: {lv.n for lv in d.levels} for d in org}
    keys = {r.key for r in regions or []}
    kept = {_same(m) for m in held or []}
    errors, seen = [], set()
    for i, m in enumerate(memberships):
        if _same(m) in kept:
            if m.department in seen:
                errors.append(
                    FieldError(path=f"/memberships/{i}", message=f"{m.department} is listed twice")
                )
            seen.add(m.department)
            continue
        if m.region is not None and m.region not in keys:  # issue 256
            message = (
                f"{m.region} isn't a region in the published release"
                if keys
                else "This client has no regions"
            )
            errors.append(FieldError(path=f"/memberships/{i}/region", message=message))
            continue
        if m.department not in levels:
            message = f"{m.department} isn't a department in the published release"
        elif m.level not in levels[m.department]:
            message = f"{m.department} has no level {m.level} in the published release"
        elif m.department in seen:
            message = f"{m.department} is listed twice"
        else:
            seen.add(m.department)
            continue
        errors.append(FieldError(path=f"/memberships/{i}", message=message))
    return errors


def _same(m: Membership) -> tuple[str, int, str, str | None]:
    """What makes a membership unchanged: its department, level, scope and region."""
    return (m.department, m.level, m.scope, m.region)


async def regions_of_release(conn: AsyncConnection) -> list[Region]:
    """Issue 256: the active release's regions; none unless the client set them."""
    release = await releases.active_release(conn)
    org = release.workflow["org"].get("regions", []) if release else []
    return [Region.model_validate(r) for r in org]


async def _held(conn: AsyncConnection, user_id: UUID) -> list[Membership]:
    rows = await conn.execute(
        text("select department, level, scope, region from app.memberships where user_id = :id"),
        {"id": user_id},
    )
    return [Membership(**r) for r in rows.mappings()]


async def _set_memberships(conn: AsyncConnection, user_id: UUID, ms: list[Membership]) -> None:
    """Replaces every membership. One the person holds may stay as it is though the live release
    retired it (issue 333): it keeps its Operaton groups (`users.sync_user` mirrors every
    membership), so open tasks of sites still on an older release stay theirs."""
    errors = membership_errors(
        await departments(conn), ms, await regions_of_release(conn), await _held(conn, user_id)
    )
    if errors:
        raise UnprocessableContent("Some memberships are not valid", errors=errors)
    await conn.execute(text("delete from app.memberships where user_id = :id"), {"id": user_id})
    for m in ms:
        await conn.execute(
            text(
                "insert into app.memberships (user_id, department, level, scope, region)"
                " values (:id, :d, :l, :s, :r)"
            ),
            {"id": user_id, "d": m.department, "l": m.level, "s": m.scope, "r": m.region},
        )


NOT_OWN_MANAGER = "Someone can't be their own manager"


async def _set_manager(conn: AsyncConnection, user_id: UUID, manager: UUID | None) -> None:
    """Issue 256: one of the client's people, never the person, and no loop back to them."""
    path = "/reports_to"
    if manager is not None:
        if manager == user_id:
            raise UnprocessableContent(
                NOT_OWN_MANAGER, errors=[FieldError(path=path, message=NOT_OWN_MANAGER)]
            )
        # the manager's own chain upward: it must not come back to the person
        chain = (
            (
                await conn.execute(
                    text(
                        "with recursive up(id, reports_to, depth) as ("
                        " select id, reports_to, 0 from app.users where id = :m and not is_system"
                        " union all select u.id, u.reports_to, up.depth + 1 from app.users u"
                        " join up on u.id = up.reports_to where up.depth < 50)"
                        " select id from up"
                    ),
                    {"m": manager},
                )
            )
            .scalars()
            .all()
        )
        if not chain:
            msg = "No such person"
            raise UnprocessableContent(msg, errors=[FieldError(path=path, message=msg)])
        if user_id in chain:
            msg = "That manager reports to this person: managers can't go round in a loop"
            raise UnprocessableContent(msg, errors=[FieldError(path=path, message=msg)])
    await conn.execute(
        text("update app.users set reports_to = :m where id = :id"), {"m": manager, "id": user_id}
    )


async def roles_of_release(conn: AsyncConnection) -> list[Role]:
    """The active release's roles; none before the first publish."""
    release = await releases.active_release(conn)
    org = release.workflow["org"].get("roles", []) if release else []
    return [Role.model_validate(r) for r in org]


def role_errors(
    org: list[Role], roles: list[str], held: set[str] = frozenset()
) -> list[FieldError]:
    known = {r.key for r in org} | held
    return [
        FieldError(path=f"/roles/{i}", message=f"{r} isn't a role in the published release")
        for i, r in enumerate(roles)
        if r not in known
    ]


def role_region_errors(
    org: list[Role], regions: list[Region], roles: list[str], role_regions: dict[str, str]
) -> list[FieldError]:
    """#510: a region only for a held role that sees by region, and one the release has."""
    by_region = {r.key for r in org if isinstance(r.sees, SeesRegion)}
    region_keys = {r.key for r in regions}
    out = []
    for role, region in role_regions.items():
        path = f"/role_regions/{role}"
        if role not in roles:
            out.append(FieldError(path=path, message=f"They don't hold {role}"))
        elif role not in by_region:
            out.append(FieldError(path=path, message=f"{role} doesn't see by region"))
        elif region not in region_keys:
            msg = f"{region} isn't a region in the published release"
            out.append(FieldError(path=path, message=msg))
    return out


async def _set_roles(
    conn: AsyncConnection,
    user_id: UUID,
    roles: list[str] | None,
    role_regions: dict[str, str] | None = None,
) -> None:
    """`roles` None keeps the roles held; `role_regions` None keeps the region of each role still
    held (#510)."""
    # a role already held but gone from the release can be kept or dropped, never newly given
    rows = await conn.execute(
        text("select role, region from app.role_holders where user_id = :id"), {"id": user_id}
    )
    held = {r.role: r.region for r in rows}
    roles = list(held) if roles is None else roles
    org = await roles_of_release(conn)
    errors = role_errors(org, roles, set(held))
    if role_regions is None:
        role_regions = {k: v for k, v in held.items() if v is not None and k in roles}
    else:
        errors += role_region_errors(org, await regions_of_release(conn), roles, role_regions)
    if errors:
        raise UnprocessableContent("Some roles are not valid", errors=errors)
    await conn.execute(text("delete from app.role_holders where user_id = :id"), {"id": user_id})
    for role in sorted(set(roles)):
        await conn.execute(
            text("insert into app.role_holders (user_id, role, region) values (:id, :r, :g)"),
            {"id": user_id, "r": role, "g": role_regions.get(role)},
        )


async def invite(
    ctx: ClientContext,
    body: UserIn,
    *,
    admin: bool = False,
    roles: list[str] | None = None,
    renew: bool = True,
    new_id: UUID | None = None,
    by: UUID | None = None,
) -> InviteOut:
    """An `invited` person with their memberships and a one-time invite, whose link goes back to
    the inviter and, sealed, to the worker to email. Someone invited who never accepted gets this
    name, these memberships if given (a client admin stays one) and a new invite in place of the
    old, whose link stops working; anyone else is a 409.

    `admin` is the owner's route: only it may invite or re-invite a client admin. Otherwise a
    client admin could renew another admin's pending invite and accept it as them (403). The
    answer is built before the commit, so a new link is never committed without being returned.
    `roles` (a proposal the owner confirmed, issue 559) are set with the memberships. Without
    `renew`, a pending invite is a 409 like anyone else here. `new_id`: the id of someone new, so
    that whoever asked can tell later that this account is the one they made. `by`: the client admin
    who invites.

    While the client is a rehearsal (issue 358) the person is created `active` and `rehearsal`, with
    the client's test password, mirrored into Operaton at once, and gets no invite or link.
    While it is being released no one is added (409)."""
    if ctx.client.stage == "releasing":  # the purge may have passed app.users already
        raise Conflict("The client is being released: add people once it is live")
    if ctx.client.stage == "rehearsal":
        return await _rehearsal_user(ctx, body, roles, new_id)
    async with ctx.db.begin() as conn:
        user_id = (
            await conn.execute(
                text(
                    "insert into app.users (id, email, name, is_client_admin)"
                    " values (coalesce(cast(:id as uuid), gen_random_uuid()), :e, :n, :a)"
                    " on conflict (email) do update set name = excluded.name,"
                    " is_client_admin = app.users.is_client_admin or excluded.is_client_admin"
                    " where :renew and app.users.status = 'invited'"
                    " and (:a or not app.users.is_client_admin) returning id"
                ),
                {"id": new_id, "e": body.email, "n": body.name, "a": admin, "renew": renew},
            )
        ).scalar_one_or_none()
        if user_id is None:
            held_by_admin = (
                await conn.execute(
                    text("select is_client_admin from app.users where email = :e"),
                    {"e": body.email},
                )
            ).scalar()
            if held_by_admin and not admin and renew:
                raise Forbidden("Only the platform owner can invite or re-invite a client admin")
            raise Conflict(
                "Email taken",
                errors=[FieldError(path="/email", message="Someone here already uses this email")],
            )
        if body.memberships is not None:
            await _set_memberships(conn, user_id, body.memberships)
        if roles is not None:
            await _set_roles(conn, user_id, roles)
        if by is not None:
            from zm_api import junk  # which imports this module

            await junk.granted(ctx, conn, user_id, by)
        answer = await _with_link(ctx, conn, user_id, "invite", timedelta(days=7))
    return answer


async def _with_link(
    ctx: ClientContext,
    conn: AsyncConnection,
    user_id: UUID,
    page: Literal["invite", "password"],
    valid: timedelta,
    made_by: UUID | None = None,
) -> InviteOut:
    """The person and a new link in place of any they had. The caller holds their row."""
    raw = token_bytes.token_urlsafe(32)
    token = f"{ctx.client.slug}.{raw}"
    await conn.execute(text("delete from app.invites where user_id = :id"), {"id": user_id})
    expires_at = (
        await conn.execute(
            text(
                "insert into app.invites (user_id, token_hash, sealed, expires_at, made_by)"
                " values (:id, :h, :sealed, now() + :valid, :by) returning expires_at"
            ),
            {
                "id": user_id,
                "h": _sha(raw),
                "sealed": secrets.seal({"token": token}),
                "valid": valid,
                "by": made_by,
            },
        )
    ).scalar_one()
    person = (await _users(conn, "u.id = :id", id=user_id))[0]
    missing = await outbox.missing_settings(conn)
    return InviteOut(
        **person.model_dump(),
        invite_path=f"/{page}/{token}",
        invite_expires_at=expires_at,
        emailed=None if missing is None else not missing,
    )


async def forgot_password(resolver: Resolver, code: str, email: str) -> None:
    """`POST /auth/password/forgot`, after its answer: a 1-hour link for the worker to email, for an
    active person of a live client who got none in the last 5 minutes. Nobody hears how it went."""
    try:
        row = await resolver.find_code(code)
        if row is None or row.status != "ready" or row.stage != "live":
            return
        ctx = await resolver.context(row)
        async with ctx.db.begin() as conn:
            user_id = (
                await conn.execute(
                    text(
                        "select id from app.users where email = :e and status = 'active'"
                        " and not is_system and not rehearsal for update"
                    ),
                    {"e": email},
                )
            ).scalar_one_or_none()
            if user_id is None:
                return
            recent = await conn.execute(
                text(
                    "select 1 from app.invites where user_id = :id"
                    " and created_at > now() - interval '5 minutes'"
                ),
                {"id": user_id},
            )
            if recent.first() is None:
                await _with_link(ctx, conn, user_id, "password", timedelta(hours=1))
    except Exception as e:  # noqa: BLE001 - its text may hold the email: only the kind is logged
        _log.error("a password link wasn't made (%s)", type(e).__name__)


async def password_link(ctx: ClientContext, user_id: UUID, by: UUID, *, admin: bool) -> InviteOut:
    """A 24-hour link for someone active to choose a new password, answered once. `admin` is the
    owner's route: it is for client admins, and the client admin's route for everyone else (403), so
    that no client admin holds a link to sign in as another."""
    if ctx.client.stage != "live":
        raise Conflict("Release the client first")
    async with ctx.db.begin() as conn:
        person = (
            await conn.execute(
                text(
                    "select is_client_admin, status = 'active' and not rehearsal as active"
                    " from app.users where id = :id and not is_system for update"
                ),
                {"id": user_id},
            )
        ).one_or_none()
        if person is None:
            raise NotFound("No such person")
        if person.is_client_admin and not admin:
            raise Forbidden("Only the platform owner can make a password link for a client admin")
        if admin and not person.is_client_admin:
            raise Forbidden("Their client admin makes this person's password link")
        if not person.active:
            raise Conflict("Only someone active can get a password link")
        answer = await _with_link(ctx, conn, user_id, "password", timedelta(hours=24), by)
    return answer


async def _rehearsal_user(
    ctx: ClientContext,
    body: UserIn,
    roles: list[str] | None = None,
    new_id: UUID | None = None,
) -> InviteOut:
    password_hash = hash_password(rehearsal_password(ctx.client))
    async with ctx.db.begin() as conn:
        user_id = (
            await conn.execute(
                text(
                    "insert into app.users (id, email, name, status, rehearsal, password_hash)"
                    " values (coalesce(cast(:id as uuid), gen_random_uuid()), :e, :n, 'active',"
                    " true, :p) on conflict (email) do nothing returning id"
                ),
                {"id": new_id, "e": body.email, "n": body.name, "p": password_hash},
            )
        ).scalar_one_or_none()
        if user_id is None:
            raise Conflict(
                "Email taken",
                errors=[FieldError(path="/email", message="Someone here already uses this email")],
            )
        if body.memberships is not None:
            await _set_memberships(conn, user_id, body.memberships)
        if roles is not None:
            await _set_roles(conn, user_id, roles)
        await sync_user(ctx, user_id, conn)
        person = (await _users(conn, "u.id = :id", id=user_id))[0]
    return InviteOut(**person.model_dump(), invite_path=None, invite_expires_at=None, emailed=False)


def rehearsal_password(client: Client) -> str:
    """The rehearsal's test password (issue 358), sealed in the registry row; 409 until the
    owner sets one in the console."""
    found = secrets.unseal(client.secrets).get(TEST_PASSWORD) if client.secrets else None
    if not found:
        raise Conflict("Set this client's test password in the console first")
    return found


# --- the owner invites a client's admin --------------------------------------------------------

owner_routes = owner_router()


@owner_routes.post("/clients/{client_id}/client-admin", status_code=201, responses=NO_STORE)
async def invite_client_admin(
    client_id: UUID, body: InviteIn, request: Request, response: Response
) -> InviteOut:
    """The client's admin (they manage people, never the flow, forms or UI), with their link."""
    ctx = await _live_client(client_id, request)
    response.headers["Cache-Control"] = "no-store"
    return await invite(ctx, UserIn(**body.model_dump()), admin=True)


async def _live_client(client_id: UUID, request: Request) -> ClientContext:
    async with request.app.state.platform.engine().connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    if row.stage != "live":
        raise Conflict("Release the client first")
    return await request.app.state.resolver.context(row)  # 503 until it's provisioned


@owner_routes.get("/clients/{client_id}/client-admins")
async def list_client_admins(client_id: UUID, request: Request) -> list[UserOut]:
    """The client's active admins: who the owner can make a password link for (issue 711)."""
    ctx = await _live_client(client_id, request)
    async with ctx.db.connect() as conn:
        return await _users(conn, "u.is_client_admin and u.status = 'active' and not u.rehearsal")


@owner_routes.post(
    "/clients/{client_id}/users/{user_id}/password-link", status_code=201, responses=NO_STORE
)
async def client_admin_password_link(
    client_id: UUID, user_id: UUID, request: Request, response: Response, owner: OwnerCtx
) -> InviteOut:
    """A link for a client admin to choose a new password (issue 711)."""
    ctx = await _live_client(client_id, request)
    response.headers["Cache-Control"] = "no-store"
    return await password_link(ctx, user_id, owner.owner_id, admin=True)


class RehearsalPasswordOut(BaseModel):
    password: str | None
    """Null until the owner sets one."""


@owner_routes.get("/clients/{client_id}/rehearsal/password")
async def get_rehearsal_password(
    client_id: UUID, request: Request, response: Response
) -> RehearsalPasswordOut:
    """The password every rehearsal user (issue 358) signs in with, for the owner only."""
    async with request.app.state.platform.engine().connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    response.headers["Cache-Control"] = "no-store"
    if row.stage == "live":  # released: the rehearsal is over
        return RehearsalPasswordOut(password=None)
    box = secrets.unseal(row.secrets) if row.secrets else {}
    return RehearsalPasswordOut(password=box.get(TEST_PASSWORD))


@owner_routes.post("/clients/{client_id}/rehearsal/password")
async def new_rehearsal_password(
    client_id: UUID, request: Request, response: Response
) -> RehearsalPasswordOut:
    """A new test password: sealed into the registry row, then every rehearsal user's password is
    re-hashed to it, so the old one stops working. Only before the client is live (409)."""
    password = token_bytes.token_urlsafe(12)
    async with request.app.state.platform.engine().begin() as conn:
        box = (
            await conn.execute(
                text(
                    "select secrets from platform.clients where id = :id and status = 'ready'"
                    " and stage <> 'live' for update"
                ),
                {"id": client_id},
            )
        ).one_or_none()
        if box is None:
            if await get_client(conn, "id", client_id) is None:
                raise NotFound("No such client")
            raise Conflict("Only a provisioned client in rehearsal has a test password")
        sealed = secrets.unseal(bytes(box[0])) if box[0] else {}
        await conn.execute(
            text("update platform.clients set secrets = :s, updated_at = now() where id = :id"),
            {"s": secrets.seal({**sealed, TEST_PASSWORD: password}), "id": client_id},
        )
        row = await get_client(conn, "id", client_id)
    # Only this instance's cache: another API replica hashes new people with the old password
    # until its resolver entry expires (60 s). shortcut: fine for a rehearsal, purge it in #363.
    request.app.state.resolver.forget(row.slug)
    ctx = await request.app.state.resolver.context(row)
    try:
        async with ctx.db.begin() as conn:
            await conn.execute(
                text("update app.users set password_hash = :p where rehearsal"),
                {"p": hash_password(password)},
            )
    except Exception as e:
        raise ServiceUnavailable(
            "The new password is saved, but the test users still have the old one."
            " Press New password again."
        ) from e
    response.headers["Cache-Control"] = "no-store"
    return RehearsalPasswordOut(password=password)


# --- the client admin: /app/admin/* ------------------------------------------------------------


async def is_client_admin(ctx: ClientContext, uid: UUID) -> bool:
    """Now: someone suspended or no longer an admin isn't, whatever they signed in with."""
    async with ctx.db.connect() as conn:
        allowed = await conn.execute(
            text(
                "select is_client_admin from app.users where id = :id and status = 'active'"
                " and not is_system"
            ),
            {"id": uid},
        )
        return bool(allowed.scalar_one_or_none())


async def client_admin(ctx: ClientCtx, uid: UserId) -> UUID:
    if not await is_client_admin(ctx, uid):
        raise Forbidden("Only the client admin can do this")
    return uid


routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)


@routes.get("/users")
async def list_users(ctx: ClientCtx, status: Status | None = None) -> list[UserOut]:
    async with ctx.db.connect() as conn:
        return await _users(conn, "u.status = :status" if status else "true", status=status)


@routes.post("/users", status_code=201, responses=NO_STORE)
async def invite_user(
    body: UserIn, ctx: ClientCtx, response: Response, me: Annotated[UUID, Depends(client_admin)]
) -> InviteOut:
    """A new invite, or a new link for someone who never accepted (Resend invite). A client admin,
    pending or not, is the owner's to invite: 403."""
    response.headers["Cache-Control"] = "no-store"
    return await invite(ctx, body, by=me)


@routes.post("/users/{user_id}/password-link", status_code=201, responses=NO_STORE)
async def user_password_link(
    user_id: UUID, ctx: ClientCtx, response: Response, me: Annotated[UUID, Depends(client_admin)]
) -> InviteOut:
    """A link for someone who forgot their password to choose a new one (issue 711). A client
    admin's is the owner's to make: 403."""
    response.headers["Cache-Control"] = "no-store"
    return await password_link(ctx, user_id, me, admin=False)


async def deactivate(conn: AsyncConnection, user_id: UUID) -> None:
    """The person can't sign in any more and is offered nowhere. The caller then hands over their
    steps (`delegation.hand_over`) and mirrors them (`sync_user`)."""
    await conn.execute(
        text("update app.users set status = 'deactivated' where id = :id"), {"id": user_id}
    )
    await _revoke_all(conn, user_id)
    # a link made before would work again once they are active again
    await conn.execute(text("delete from app.invites where user_id = :id"), {"id": user_id})
    # nobody covers for them any more, nor they for anyone (issue 674); the worker's sweep then
    # takes back what a cover still holds
    await conn.execute(
        text("delete from app.away where user_id = :id or cover = :id"), {"id": user_id}
    )


@routes.patch("/users/{user_id}")
async def update_user(
    user_id: UUID, body: UserPatch, ctx: ClientCtx, me: Annotated[UUID, Depends(client_admin)]
) -> UserOut:
    """New memberships and/or status, then the Operaton mirror. If Operaton fails (502) the change
    is kept, and the reconciler finishes the mirror (`users.resync`), as does sending it again.
    403 for a change that lets the client admin themselves delete cases for good (issue 556)."""
    from zm_api import junk  # which imports this module

    if body.status == "deactivated" and user_id == me:
        raise Conflict("You can't deactivate yourself")
    async with ctx.db.begin() as conn:
        if body.status == "deactivated":
            # every active client admin and the person, locked together in id order: of two
            # admins deactivating each other at once, the second waits and then sees the first's
            # change; and a publish moving people (`org_moves.apply`, which locks them in id
            # order too) never holds one of these rows while waiting for another
            locked = await conn.execute(
                text(
                    "select id, is_client_admin and status = 'active' and not is_system"
                    " from app.users where (is_client_admin and status = 'active'"
                    " and not is_system) or id = :id order by id for update"
                ),
                {"id": user_id},
            )
            admins = {row_id for row_id, admin in locked if admin}
            if not admins - {user_id}:
                raise Conflict("The client must keep an active client admin")
        found = await conn.execute(
            text("update app.users set unsynced_since = now() where id = :id returning 1"),
            {"id": user_id},
        )
        if found.first() is None:
            raise NotFound("No such person")
        before = await junk.rights(conn, user_id)
        if body.memberships is not None:
            await _set_memberships(conn, user_id, body.memberships)
        if body.roles is not None or body.role_regions is not None:
            await _set_roles(conn, user_id, body.roles, body.role_regions)
        await junk.granted(ctx, conn, user_id, me, before)
        if "reports_to" in body.model_fields_set:
            await _set_manager(conn, user_id, body.reports_to)
        if body.status == "deactivated":
            await deactivate(conn, user_id)
        elif body.status == "active":
            await conn.execute(
                text(
                    "update app.users set status = case when password_hash is null"
                    " then 'invited' else 'active' end where id = :id"
                ),
                {"id": user_id},
            )
        await junk.lapse(conn, user_id)
    returned: list[str] = []
    if body.status == "deactivated":
        # after the change (the last-admin rule may refuse it): sent again, this finishes the hand
        # over an engine failure interrupted
        to = None if body.open_steps in (None, "group") else body.open_steps
        await delegation.hand_over(ctx, user_id, to, me, returned=returned)
    await sync_user(ctx, user_id)
    user = await _user(ctx, user_id)
    return user.model_copy(update={"returned_steps": len(returned)}) if returned else user


@routes.get("/departments")
async def list_departments(ctx: ClientCtx) -> list[Department]:
    """What memberships may name: the active release's departments and levels."""
    async with ctx.db.connect() as conn:
        return await departments(conn)


@routes.get("/roles")
async def list_roles(ctx: ClientCtx) -> list[Role]:
    """What `roles` may name: the active release's roles."""
    async with ctx.db.connect() as conn:
        return await roles_of_release(conn)


class PeopleSettings(BaseModel):
    """Issue 256: what People shows beyond departments and roles."""

    regions: list[Region]
    """The published `org.regions`: the Region column shows only when there are some."""
    uses_managers: bool
    """A published flow has a `manager_of` approver."""
    without_manager: int
    """Active people with no manager set, counted only when `uses_managers`."""


def uses_managers(workflow: Any) -> bool:
    return any(
        "manager_of" in policy.approver(link)
        for t, _ in approvals._tasks(workflow)
        for link in (t.get("approval") or {}).get("chain", [])
    )


@routes.get("/people-settings")
async def people_settings(ctx: ClientCtx) -> PeopleSettings:
    async with ctx.db.connect() as conn:
        release = await releases.active_release(conn)
        regions = await regions_of_release(conn)
        used = release is not None and uses_managers(release.workflow)
        count = 0
        if used:
            count = (
                await conn.execute(
                    text(
                        # a deactivated manager is no manager (tasks.managers): count them too
                        "select count(*) from app.users u where u.status = 'active'"
                        " and not u.is_system and not exists (select 1 from app.users m"
                        " where m.id = u.reports_to and m.status = 'active')"
                    )
                )
            ).scalar_one()
    return PeopleSettings(regions=regions, uses_managers=used, without_manager=count)


# --- out of office: /app/people/{id}/away ------------------------------------------------------

people_routes = client_router()


class AwayIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    starts_on: date
    ends_on: date
    """The last day away: a window lasts at most 90 days, both days included (issue 674)."""
    cover: UUID
    """Who covers: they get the person's tasks and roles while the window lasts."""


class AwayOut(AwayIn):
    cover_name: str


def _away(found: delegation.Away) -> AwayOut:
    return AwayOut(
        starts_on=found.starts_on,
        ends_on=found.ends_on,
        cover=found.cover,
        cover_name=found.cover_name,
    )


@people_routes.get("/people/{person_id}/away")
async def get_away(person_id: UUID, ctx: ClientCtx, uid: UserId) -> AwayOut | None:
    """The person's out-of-office window, or null. The person or a client admin."""
    found = await delegation.get_away(ctx, uid, person_id)
    return _away(found) if found else None


@people_routes.put("/people/{person_id}/away")
async def put_away(person_id: UUID, body: AwayIn, ctx: ClientCtx, uid: UserId) -> AwayOut:
    """Set the window (replacing any). The worker hands their tasks to the cover while it is
    on and takes them back after."""
    return _away(
        await delegation.put_away(ctx, uid, person_id, body.starts_on, body.ends_on, body.cover)
    )


@people_routes.delete("/people/{person_id}/away", status_code=204)
async def delete_away(person_id: UUID, ctx: ClientCtx, uid: UserId) -> None:
    await delegation.delete_away(ctx, uid, person_id)
