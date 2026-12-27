"""People (#22): seeding a client's users, creating owners, and mirroring users into Operaton.

`sync_user` keeps a client user and their department levels in that client's Operaton (D6): the
Operaton user has the same uuid and an unusable random password (nobody signs in to Operaton),
and belongs to exactly the `<dept>__L<n>` groups of its memberships. The compiler lists every
level that may act (`or_above`), so a user needs only their own level's group. S2-23 reuses it.
"""

import logging
import secrets as token_bytes
from collections import Counter
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import auth
from zm_api.context import ClientContext, PlatformRegistry
from zm_api.errors import Conflict, NotFound
from zm_api.operaton import OperatonClient
from zm_schema import group_id, role_group
from zm_schema.groups import region_group
from zm_schema.semantics import LEVEL_GROUP, REGION_GROUP, ROLE_GROUP

_log = logging.getLogger("zm_api.users")


def _ours(group: str) -> bool:
    """Exactly the `<dept>__L<n>`, `<dept>__L<n>__r_<region>` (issue 256) and `role__<key>`
    groups we manage; anything else (operaton-admin, audit__Legacy, legal__L0) is left alone."""
    return any(p.fullmatch(group) for p in (LEVEL_GROUP, REGION_GROUP, ROLE_GROUP))


async def mirror(
    op: OperatonClient, user_id: UUID, *, name: str, email: str, groups: set[str]
) -> None:
    """Make Operaton's copy of a user match: exists, and is in exactly `groups` of ours.

    Reads before it writes, because creating a user or group twice is a 400 and adding a
    membership twice is a 500 in Operaton 2.1.5.
    """
    uid = str(user_id)
    try:
        await op.user_profile(uid)
    except NotFound:
        first, _, last = name.partition(" ")
        await op.create_user(
            uid,
            first_name=first,
            last_name=last or first,
            email=email,
            password=token_bytes.token_urlsafe(24),  # 32 chars, unusable: never stored or shown
        )
    current = {g["id"] for g in await op.groups_of(uid) if _ours(g["id"])}
    for group in sorted(groups - current):
        try:
            await op.group(group)
        except NotFound:  # publishing (#23) normally creates the groups; seeding may come first
            if ROLE_GROUP.fullmatch(group):
                await op.create_group(group, group.removeprefix("role__"))
            elif REGION_GROUP.fullmatch(group):
                level, _, region = group.partition("__r_")
                dept, _, n = level.partition("__L")
                await op.create_group(group, f"{dept} L{n} {region}")
            else:
                dept, _, level = group.partition("__L")
                await op.create_group(group, f"{dept} L{level}")
        await op.add_member(group, uid)
    for group in sorted(current - groups):
        await op.remove_member(group, uid)


def groups_for(levels: Iterable[tuple[str, int, str | None]], roles: Iterable[str]) -> set[str]:
    """The Operaton groups of an active person with these memberships (department, level,
    region) and roles: what `sync_user` mirrors, and what Needs attention (#423) counts as held."""
    levels = list(levels)
    return (
        {group_id(d, n) for d, n, _ in levels}
        | {region_group(d, n, r) for d, n, r in levels if r}  # issue 256: opt-in regions
        | {role_group(r) for r in roles}
    )


async def sync_user(ctx: ClientContext, user_id: UUID, conn: AsyncConnection | None = None) -> None:
    """Mirror one of `ctx`'s users into its Operaton; only an active user keeps groups. With
    `conn`, it mirrors what that open transaction holds, so a failure can roll the change back.
    Once mirrored it clears `unsynced_since`, unless a newer change has set it again since."""
    async with ctx.db.connect() if conn is None else nullcontext(conn) as db:
        user = (
            (
                await db.execute(
                    text(
                        "select id, email, name, status, unsynced_since from app.users"
                        " where id = :id"
                    ),
                    {"id": user_id},
                )
            )
            .mappings()
            .one()
        )
        rows = await db.execute(
            text("select department, level, region from app.memberships where user_id = :id"),
            {"id": user_id},
        )
        levels = rows.all()
        roles = (
            (
                await db.execute(
                    text("select role from app.role_holders where user_id = :id"), {"id": user_id}
                )
            )
            .scalars()
            .all()
        )
    groups = groups_for(levels, roles) if user["status"] == "active" else set()
    await mirror(ctx.operaton, user["id"], name=user["name"], email=user["email"], groups=groups)
    if user["unsynced_since"] is not None:
        async with ctx.db.begin() if conn is None else nullcontext(conn) as db:
            await db.execute(
                text(
                    "update app.users set unsynced_since = null"
                    " where id = :id and unsynced_since = :seen"
                ),
                {"id": user_id, "seen": user["unsynced_since"]},
            )


async def resync(ctx: ClientContext, older_than: float = 120.0) -> Counter[str]:
    """Mirror again each user whose change didn't reach Operaton (a 502 after `PATCH
    /app/admin/users/{id}`) for more than `older_than` seconds; the reconciler runs it each pass.
    Counts `mirrored` and `mirror_failed` (tried again next pass)."""
    async with ctx.db.connect() as conn:
        ids = (
            (
                await conn.execute(
                    text(
                        "select id from app.users"
                        " where unsynced_since < now() - make_interval(secs => :age)"
                    ),
                    {"age": older_than},
                )
            )
            .scalars()
            .all()
        )
    counts: Counter[str] = Counter()
    for user_id in ids:
        try:
            await sync_user(ctx, user_id)
            counts["mirrored"] += 1
        except Exception:  # engine down: the rest fail too, and the next pass tries again
            _log.exception("mirroring user %s failed", user_id, extra={"client": ctx.client.slug})
            counts["mirror_failed"] += 1
    return counts


@dataclass(frozen=True)
class Seeded:
    email: str
    id: UUID
    password: str | None  # only for users created by this run; existing users keep theirs


def _memberships(u: dict[str, Any]) -> list[dict[str, Any]]:
    """A `seed_users` row's memberships: `memberships`, else its one `department` and `level`."""
    if "memberships" in u:
        return [{"region": None, **m} for m in u["memberships"]]
    return [{"department": u["department"], "level": u["level"], "region": u.get("region")}]


async def seed_users(
    ctx: ClientContext,
    users: list[dict[str, Any]],
    *,
    password: str | None = None,
    rehearsal: bool = False,
    only_new: bool = False,
    cast: bool = False,
) -> list[Seeded]:
    """Demo users until invites exist (S2-23): `[{email, name, department, level}]`, each
    optionally with `region`, `role` (a role key it holds), `reports_to` (a manager's email: one in
    the list or already there) and `admin` (a client admin). Instead of `department`, `level` and
    `region`, `memberships` lists several (`[{department, level, region}]`, maybe none), and
    `roles` the roles held besides `role` (#528), each for its region in `role_regions` (#510; one
    they hold it for already stays). Creates missing users as active
    with `password`, else a generated one, sets each one's membership, then mirrors them into
    Operaton. `rehearsal` marks new users as a rehearsal's (#359) and refuses (409) an email a real
    user has; `cast` marks those it creates as the cast's own and brings back one it had retired
    (issue 529); `only_new` refuses any email someone has, checked by the insert itself. Either
    refusal changes nobody. Managers and client admins are set only on users this run created or,
    in a rehearsal, on rehearsal users. Running it again changes nobody's password. A mirror that
    fails is left to the reconciler (`unsynced_since`, as `resync` reads it): the new passwords are
    still returned, since a second run would only say "unchanged"."""
    out: list[Seeded] = []
    fixed = auth.hash_password(password) if password else None  # one hash for the whole cast
    async with ctx.db.begin() as conn:
        for u in users:
            found = await _user_of(conn, u["email"])
            new = None
            if found is None:
                new = password or token_bytes.token_urlsafe(12)
                existing = (
                    await conn.execute(
                        text(
                            "insert into app.users"
                            " (email, name, password_hash, status, rehearsal, cast_as)"
                            " values (:e, :n, :h, 'active', :r, :c)"
                            " on conflict (email) do nothing returning id"
                        ),
                        {
                            "e": u["email"],
                            "n": u["name"],
                            "h": fixed or auth.hash_password(new),
                            "r": rehearsal,
                            "c": "member" if cast else None,
                        },
                    )
                ).scalar_one_or_none()
                if existing is None:  # someone added the email since the select
                    new, found = None, await _user_of(conn, u["email"])
            if found is not None:
                existing, was_rehearsal = found
                if only_new or (rehearsal and not was_rehearsal):
                    raise Conflict(f"{u['email']} is taken")  # rolls the whole run back
                if cast:
                    await conn.execute(
                        text(
                            "update app.users set status = 'active', cast_as = 'member'"
                            # one a person has activated since stays theirs
                            " where id = :id and cast_as = 'retired' and status = 'deactivated'"
                        ),
                        {"id": existing},
                    )
            for m in _memberships(u):
                await conn.execute(
                    text(
                        "insert into app.memberships (user_id, department, level, region)"
                        " values (:id, :d, :l, :r) on conflict (user_id, department)"
                        " do update set level = excluded.level,"
                        " region = coalesce(excluded.region, app.memberships.region)"
                    ),
                    {"id": existing, "d": m["department"], "l": int(m["level"]), "r": m["region"]},
                )
            for role in dict.fromkeys(
                [*([u["role"]] if u.get("role") else []), *u.get("roles", [])]
            ):
                await conn.execute(
                    text(
                        "insert into app.role_holders (user_id, role, region)"
                        " values (:id, :r, :g) on conflict (user_id, role) do update"
                        " set region = coalesce(app.role_holders.region, excluded.region)"
                    ),
                    {"id": existing, "r": role, "g": (u.get("role_regions") or {}).get(role)},
                )
            out.append(Seeded(u["email"], existing, new))
        for u, s in zip(users, out, strict=True):  # after the loop: every manager exists by now
            if (u.get("reports_to") or u.get("admin")) and (rehearsal or s.password):
                await conn.execute(
                    text(
                        "update app.users set is_client_admin = is_client_admin or :a,"
                        " reports_to = coalesce((select id from app.users where email = :m),"
                        " reports_to) where id = :id"
                    ),
                    {"id": s.id, "a": bool(u.get("admin")), "m": u.get("reports_to")},
                )
    for s in out:
        try:
            await sync_user(ctx, s.id)
        except Exception:  # engine down: the reconciler mirrors them later
            _log.exception(
                "mirroring seeded user %s failed", s.id, extra={"client": ctx.client.slug}
            )
            async with ctx.db.begin() as conn:
                await conn.execute(
                    text(
                        "update app.users set unsynced_since = coalesce(unsynced_since, now())"
                        " where id = :id"
                    ),
                    {"id": s.id},
                )
    return out


async def _user_of(conn: AsyncConnection, email: str) -> tuple[UUID, bool] | None:
    row = (
        await conn.execute(
            text("select id, rehearsal from app.users where email = :e"), {"e": email}
        )
    ).first()
    return None if row is None else (row[0], row[1])


async def create_owner(platform: PlatformRegistry, email: str, name: str, password: str) -> UUID:
    """A platform owner for the owner console (`zm-api owners create`)."""
    async with platform.engine().begin() as conn:
        return (
            await conn.execute(
                text(
                    "insert into platform.owners (email, name, password_hash)"
                    " values (:e, :n, :h) returning id"
                ),
                {"e": email, "n": name, "h": auth.hash_password(password)},
            )
        ).scalar_one()
