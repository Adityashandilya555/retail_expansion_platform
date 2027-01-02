"""The rehearsal cast (#359): test people for a client that isn't live yet.

`POST /owner/clients/{id}/rehearsal/cast` makes one member per persona the preview knows
(`preview.people_of`: each department level, each region approver, each role holder, and each
person the brief says holds several positions), seeded with the client's test password (#358) and
mirrored into its Operaton by `users.seed_users`. A member holds every department level and role
of its persona (#528): a role outside departments makes a member with that role and no department.
Managers are the next level up in the member's first department, and the first top-level "admin"
persona is the test client admin. Each member's email comes from its persona, so running it again
adds only who is missing, and retires the ones it made that the draft no longer needs (issue 529),
never a member added by hand. Every route is a 409 unless the client's stage is `rehearsal`.

Sample sites (#360): `POST .../rehearsal/sites` makes cases with `preview_mock.dataset` (values and
stage positions) and starts each through the import path (`imports.start_imported`) as the test
client admin, under one `app.imports` row, so the Sites import's Undo removes the batch. The data
lists the flow's lookups and list-backed selects read get sample rows under the same import. The
person fields a site has passed name members of the cast, so every open step has someone (#530).
"""

import logging
import random
import re
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from zm_api import (
    delegation,
    hooks,
    imports,
    junk,
    lists,
    lookups,
    people,
    preview,
    preview_mock,
    reassign,
    release,
    tasks,
)
from zm_api.context import MAX_SEATS, ClientContext, Preview, Seat, owner_router
from zm_api.drafts import owner_client
from zm_api.errors import (
    ApiError,
    Conflict,
    FieldError,
    FormInvalid,
    NotFound,
    UnprocessableContent,
)
from zm_api.people import Name, UserOut
from zm_api.users import groups_for, seed_users, sync_user
from zm_schema.approvals import forms_of
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.missing import Placed
from zm_schema.uniques import Rule, fingerprint, rules_for

_log = logging.getLogger("zm_api.rehearsal")

NOT_REHEARSAL = "Only a client in rehearsal has a rehearsal cast"


async def rehearsal_client(ctx: Annotated[ClientContext, Depends(owner_client)]) -> ClientContext:
    if ctx.client.stage != "rehearsal":
        raise Conflict(NOT_REHEARSAL)
    return ctx


RehearsalClient = Annotated[ClientContext, Depends(rehearsal_client)]


def email_of(slug: str, *parts: object) -> str:
    """`legal.l1.west@pilot.rehearsal.test`: `.test` never delivers mail."""
    local = re.sub(r"[^a-z0-9]+", ".", ".".join(str(p) for p in parts if p).lower()).strip(".")
    return f"{local or 'member'}@{slug}.rehearsal.test"


def cast_of(slug: str, workflow: Mapping[str, Any]) -> list[dict[str, Any]]:
    """`seed_users` rows, one per persona: its department levels and roles (#528)."""
    departments = {d["key"]: d for d in workflow["org"]["departments"]}
    described = {(w.seats, w.roles): name for name, w in preview.described(workflow)}
    found = preview.people_of(workflow)
    emails: dict[tuple[Any, Any], str] = {}
    for p in found:
        # from the persona's positions, as before #528; a person the brief describes, from their
        # name, then their positions too when someone has that email already: one email is one login
        parts = [x for s in p.seats for x in (s.department, f"l{s.level}", s.region)] + [*p.roles]
        name = described.get((p.seats, p.roles))
        email = email_of(slug, *(parts if name is None else [name]))
        n = 1
        while email in emails.values():
            email = email_of(slug, name, *parts, *([n] if n > 1 else []))
            n += 1
        emails[p.seats, p.roles] = email

    def above(department: str, level: int) -> int | None:
        return min(
            (lv["n"] for lv in departments[department]["levels"] if lv["n"] > level), default=None
        )

    def top(p: Preview) -> bool:
        [seat] = p.seats if len(p.seats) == 1 else [None]
        return (
            seat is not None
            and seat.region is None
            and not p.roles
            and above(seat.department, seat.level) is None
        )

    def manager(p: Preview) -> str | None:
        if not p.seats:
            return None
        home = p.seats[0]
        up = above(home.department, home.level)
        return None if up is None else emails[Preview.of(home.department, up).seats, ()]

    tops = [p for p in found if top(p)]
    named = [p for p in tops if "admin" in _level_name(departments, p.seats[0]).lower()]
    admin = (named or tops)[0]
    return [
        {
            "email": emails[p.seats, p.roles],
            "name": p.label,
            "memberships": [
                {"department": s.department, "level": s.level, "region": s.region} for s in p.seats
            ],
            "roles": list(p.roles),
            "role_regions": preview.role_regions(workflow, p),
            "reports_to": manager(p),
            "admin": p is admin,
        }
        for p in found
    ]


def _level_name(departments: Mapping[str, Any], seat: Seat) -> str:
    return next(
        lv.get("name", "") for lv in departments[seat.department]["levels"] if lv["n"] == seat.level
    )


async def _retired(ctx: ClientContext, email: str) -> bool:
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text(
                "select 1 from app.users where email = :e and cast_as = 'retired'"
                " and status = 'deactivated'"
            ),
            {"e": email},
        )
        return found.first() is not None


MEMBERS = "u.rehearsal and (u.cast_as is distinct from 'retired' or u.status = 'active')"
"""The rehearsal's people, without those the cast has retired."""


async def members(ctx: ClientContext) -> list[UserOut]:
    async with ctx.db.connect() as conn:
        return await people._users(conn, MEMBERS)


def leaving(rows: Iterable[Any], needed: Iterable[str]) -> list[UUID]:
    """Which of `rows` (`id`, `email`, `made`: active and the cast's own, `admin`: an active client
    admin) the cast `needed` (emails) retires; an admin only while another one stays."""
    keep = {e.lower() for e in needed}
    out = [r for r in rows if r.made and str(r.email).lower() not in keep]
    gone = {r.id for r in out}
    stays = any(r.admin and r.id not in gone for r in rows)
    return [r.id for r in out if stays or not r.admin]


@asynccontextmanager
async def _casting(ctx: ClientContext) -> AsyncIterator[None]:
    """One cast at a time, from reading the draft on: an older one would retire the people a newer
    one has just made. 409 while another runs. A session's lock, on a connection of its own: no
    transaction stays open while the engine is called."""
    async with ctx.db.connect() as held:
        got = await held.execute(text("select pg_try_advisory_lock(hashtext('zm_rehearsal_cast'))"))
        taken = got.scalar_one()
        await held.commit()  # the lock outlives the transaction that took it
        if not taken:
            raise Conflict("The cast is being made right now. Try again in a moment")
        try:
            yield
        finally:
            await held.execute(text("select pg_advisory_unlock(hashtext('zm_rehearsal_cast'))"))
            await held.commit()


async def retire(ctx: ClientContext, needed: Sequence[str]) -> None:
    """Deactivates the people an earlier cast made whose email isn't one of `needed` (issue 529),
    as People does: they leave the pickers and inboxes, and each step they hold goes back to its
    group; one with nobody left to do it shows under Needs attention. Not a member added by hand,
    nor one someone activated again since. The client keeps an active client admin. A step whose
    case someone is changing is a 409 once all else is done: the next cast hands it over."""
    async with ctx.db.begin() as conn:
        found = await conn.execute(
            text(  # locked in id order, with every active admin, as `people.update_user` does
                "select id, email, coalesce(cast_as = 'member', false) and status = 'active'"
                " as made, is_client_admin and status = 'active' as admin from app.users"
                " where not is_system and (cast_as = 'member'"
                " or (is_client_admin and status = 'active')) order by id for update"
            )
        )
        out = leaving(found.all(), needed)
        for user_id in out:
            await conn.execute(
                text(
                    "update app.users set cast_as = 'retired', unsynced_since = now()"
                    " where id = :id"
                ),
                {"id": user_id},
            )
            await people.deactivate(conn, user_id)
        for user_id in out:  # after every row: it takes the last lock
            await junk.lapse(conn, user_id)
    async with ctx.db.connect() as conn:
        gone = await conn.execute(  # an earlier run's too: it may have been stopped half-way
            text(
                "select id, unsynced_since is not null as unsynced from app.users"
                " where cast_as = 'retired' and status = 'deactivated' order by id"
            )
        )
        retired = gone.all()
        if not retired:
            return
        system = await hooks._system_user(conn)
    busy = None
    for r in retired:
        try:
            await delegation.hand_over(ctx, r.id, None, system)
        except reassign.Busy as e:
            busy = e
        if r.unsynced:
            try:
                await sync_user(ctx, r.id)
            except Exception:  # engine down: the reconciler mirrors them later
                _log.exception(
                    "mirroring retired member %s failed", r.id, extra={"client": ctx.client.slug}
                )
    if busy is not None:
        raise busy


async def _give_back(ctx: ClientContext, user_id: UUID, taken: Any, left: Any) -> None:
    """What `trim` took from someone (`taken`), unless they no longer hold just what it `left`:
    then someone has changed them on People since, and that stands. Each is their seats, then their
    roles with a region. Compared by what they hold: `unsynced_since` changes with every mirror."""
    seats, roles = taken
    async with ctx.db.begin() as conn:
        await conn.execute(  # People's edits lock it too
            text("select 1 from app.users where id = :id for update"), {"id": user_id}
        )
        now = [
            {tuple(r) for r in await conn.execute(text(sql), {"id": user_id})}
            for sql in (
                "select department, level, region from app.memberships where user_id = :id",
                "select role, region from app.role_holders where user_id = :id",
            )
        ]
        if now != [set(x) for x in left]:
            return
        for d, n, r in seats:
            await conn.execute(
                text(
                    "insert into app.memberships (user_id, department, level, region)"
                    " values (:id, :d, :n, :r) on conflict do nothing"
                ),
                {"id": user_id, "d": d, "n": n, "r": r},
            )
        for role, region in roles:
            await conn.execute(
                text(
                    "insert into app.role_holders (user_id, role, region)"
                    " values (:id, :k, :r) on conflict do nothing"
                ),
                {"id": user_id, "k": role, "r": region},
            )


async def trim(ctx: ClientContext, cast: Iterable[Mapping[str, Any]]) -> None:
    """Takes from the people the cast made (`cast`: its rows now) the departments, levels and roles
    the draft no longer gives them: `seed_users` only adds. One the brief describes keeps their
    email, which is their name, when their positions change. A step they hold only through one they
    lose goes back to its group first, so a 409 (a case being changed) leaves the rest to the next
    cast. Members added by hand, or activated again by someone, are left alone."""
    wanted = {str(m["email"]).lower(): m for m in cast}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select u.id, u.email,"
                " coalesce((select jsonb_agg(jsonb_build_array(m.department, m.level, m.region))"
                " from app.memberships m where m.user_id = u.id), '[]') as seats,"
                " coalesce((select jsonb_agg(jsonb_build_array(r.role, r.region))"
                " from app.role_holders r"
                " where r.user_id = u.id), '[]') as roles"
                " from app.users u where u.cast_as = 'member' and lower(u.email) = any(:e)"
                " order by u.id"
            ),
            {"e": sorted(wanted)},
        )
        people_ = rows.all()
    system = None
    for p in people_:
        want = wanted[str(p.email).lower()]
        seats = {(m["department"], int(m["level"]), m["region"]) for m in want["memberships"]}
        roles = set(want["roles"])
        old_seats = {(d, int(n), r) for d, n, r in p.seats} - seats
        old_roles = {k for k, _ in p.roles} - roles
        if not old_seats and not old_roles:
            continue
        lost, kept = groups_for(old_seats, old_roles), groups_for(seats, roles)

        def theirs(groups: set[str], lost: set[str] = lost, kept: set[str] = kept) -> bool:
            return bool(groups & lost) and not groups & kept

        if system is None:
            async with ctx.db.connect() as conn:
                system = await hooks._system_user(conn)
        await delegation.hand_over(ctx, p.id, None, system, theirs)
        async with ctx.db.begin() as conn:
            for d, n, _r in sorted(old_seats, key=str):
                await conn.execute(
                    text(
                        "delete from app.memberships"
                        " where user_id = :id and department = :d and level = :n"
                    ),
                    {"id": p.id, "d": d, "n": n},
                )
            await conn.execute(
                text("delete from app.role_holders where user_id = :id and role = any(:r)"),
                {"id": p.id, "r": sorted(old_roles)},
            )
            await conn.execute(  # `seed_users` mirrors them, or the reconciler does
                text("update app.users set unsynced_since = now() where id = :id"), {"id": p.id}
            )
        try:  # a step they took while the first ones were handed back; they can take none now
            await delegation.hand_over(ctx, p.id, None, system, theirs)
        except BaseException:  # the next cast finds them as they were, and does it all again
            held = {(d, int(n), r) for d, n, r in p.seats}
            gone = {(k, r) for k, r in p.roles if k in old_roles}
            left = held - old_seats, {(k, r) for k, r in p.roles} - gone
            await _give_back(ctx, p.id, (sorted(old_seats, key=str), sorted(gone, key=str)), left)
            raise


routes = owner_router()


@routes.post("/clients/{client_id}/rehearsal/cast")
async def create_cast(client_id: UUID, ctx: RehearsalClient) -> list[UserOut]:
    """One rehearsal member per persona of the draft, with the test password (409 until set).
    Again, it adds who is missing, takes back positions the draft no longer gives, and retires
    those it made that the draft no longer needs: they are deactivated. The steps they held go back
    to their group. Members added by hand stay.
    Answers every member. 422 when the draft can't be published."""
    password = people.rehearsal_password(ctx.client)
    async with _casting(ctx):
        workflow = (await preview.draft_release(ctx)).workflow
        cast = cast_of(ctx.client.slug, workflow)
        await trim(ctx, cast)
        await seed_users(ctx, cast, password=password, rehearsal=True, cast=True)
        await retire(ctx, [m["email"] for m in cast])
    return await members(ctx)


@routes.get("/clients/{client_id}/rehearsal/members")
async def list_members(client_id: UUID, ctx: RehearsalClient) -> list[UserOut]:
    """The rehearsal's people, by name."""
    return await members(ctx)


class CastMembershipIn(BaseModel):
    department: str
    """A key of the draft's `org.departments`."""
    level: int
    """One of that department's levels."""
    region: str | None = None
    """A key of the draft's `org.regions`."""


Held = tuple[Any, str]
"""A membership or role of `MemberIn` and the path of its errors ("": the single fields')."""


class MemberIn(BaseModel):
    name: Name
    department: str | None = None
    """With `level`: one department level, as before a member could hold several; else
    `memberships`."""
    level: int | None = None
    role: str | None = None
    """A key of the draft's `org.roles`; more in `roles`."""
    region: str | None = None
    """The region of `department`'s membership: a key of the draft's `org.regions`."""
    memberships: list[CastMembershipIn] = Field([], max_length=MAX_SEATS)
    """The department levels they hold, one per department; none: they hold only roles."""
    roles: list[str] = Field([], max_length=MAX_SEATS)
    """Keys of the draft's `org.roles` they hold."""
    manager: UUID | None = None
    """Another rehearsal member."""
    admin: bool = False
    """A test client admin too (the cast makes one; the owner may add more)."""

    def held(self) -> tuple[list[Held], list[Held]]:
        """Every membership and role with the path an error about it names; the single fields
        first."""
        seats = [(m, f"/memberships/{i}") for i, m in enumerate(self.memberships)]
        if self.department is not None or self.level is not None:
            one = CastMembershipIn(
                department=self.department or "", level=self.level or 0, region=self.region
            )
            seats.insert(0, (one, ""))
        roles = [(r, f"/roles/{i}") for i, r in enumerate(self.roles)]
        if self.role:
            roles.insert(0, (self.role, "/role"))
        return seats, roles


def member_errors(org: Mapping[str, Any], seats: list[Held], roles: list[Held]) -> list[FieldError]:
    """Why a member's positions don't fit the draft's org: the draft, not the published release
    People checks, since a rehearsal tries the draft (issue 528)."""
    departments = {d["key"]: {lv["n"] for lv in d["levels"]} for d in org["departments"]}
    regions = {r["key"] for r in org.get("regions", [])}
    known = {r["key"] for r in org.get("roles", [])}
    errors, seen = [], set()
    if not seats and not roles:
        errors.append(FieldError(path="/memberships", message="Give a department or a role"))
    for m, at in seats:
        if m.department not in departments:
            message, path = "The draft has no such department", at or "/department"
        elif m.level not in departments[m.department]:
            message, path = "The department has no such level", at or "/level"
        elif m.department in seen:
            message, path = f"{m.department} is listed twice", at or "/department"
        else:
            message = path = ""
        if message:
            errors.append(FieldError(path=path, message=message))
        seen.add(m.department)
        if m.region and m.region not in regions:
            path = f"{at}/region" if at else "/region"
            errors.append(FieldError(path=path, message="The draft has no such region"))
    for r, at in roles:
        if r not in known:
            errors.append(FieldError(path=at, message="The draft has no such role"))
    return errors


@routes.post("/clients/{client_id}/rehearsal/members", status_code=201)
async def add_member(client_id: UUID, body: MemberIn, ctx: RehearsalClient) -> UserOut:
    """One more rehearsal member, holding any department levels and roles of the draft (422 when
    one doesn't fit it); the email comes from the name (409 when someone has it)."""
    password = people.rehearsal_password(ctx.client)
    workflow = (await preview.draft_release(ctx)).workflow
    org = workflow["org"]
    held, holds = body.held()
    errors = member_errors(org, held, holds)
    seats = [m for m, _ in held]
    roles = list(dict.fromkeys(r for r, _ in holds))
    email = email_of(ctx.client.slug, body.name)
    async with ctx.db.connect() as conn:
        manager = (
            await conn.execute(
                text("select email from app.users where id = :id and rehearsal"),
                {"id": body.manager},
            )
        ).scalar_one_or_none()
    if body.manager and manager is None:
        errors.append(FieldError(path="/manager", message="No such rehearsal member"))
    if errors:
        raise UnprocessableContent("The member doesn't fit the draft", errors=errors)
    row = {
        "name": body.name,
        "email": email,
        "memberships": [m.model_dump() for m in seats],
        "roles": roles,
        "role_regions": preview.role_regions(
            workflow,
            Preview(tuple(Seat(m.department, m.level, m.region) for m in seats), "", tuple(roles)),
        ),
        "reports_to": manager,
        "admin": body.admin,
    }
    try:  # the insert decides: two adds of one name at once give one 201 and one 409
        [seeded] = await seed_users(ctx, [row], password=password, rehearsal=True, only_new=True)
    except Conflict:
        why = f"{email} is taken: pick another name"
        if await _retired(ctx, email):  # nobody the list shows has it
            why = (
                f"{email} belongs to a test person the cast retired: pick another name, or"
                " activate them again on the People page"
            )
        raise Conflict(
            "Email taken",
            errors=[FieldError(path="/name", message=why)],
        ) from None
    async with ctx.db.connect() as conn:
        return (await people._users(conn, "u.id = :id", id=seeded.id))[0]


@routes.get("/clients/{client_id}/release/preview")
async def release_preview(client_id: UUID, ctx: RehearsalClient) -> release.ReleasePreview:
    """What Release (issue 363) removes: the console's confirmation shows it."""
    return await release.preview(ctx)


# --- sample sites (#360) -------------------------------------------------------------------------

SAMPLE = "Sample "
"""A sample batch's `app.imports.file_name` starts with it: "Sample 20 Store launch"."""
LIST_ROWS = 5
"""Sample rows each data list a sample batch reads gets."""

ListRow = tuple[str, dict[str, Any]]
"""A data list row: its id and values."""


def form_fields(workflow: Mapping[str, Any], form_keys: Iterable[str]) -> set[str]:
    forms = workflow.get("forms", {})
    return {
        c["field"]
        for k in form_keys
        for section in forms.get(k, {}).get("sections", [])
        for row in section["rows"]
        for c in row
    }


def site_fields(workflow: Mapping[str, Any], flow: Mapping[str, Any], done: set[str]) -> set[str]:
    """What a site has filled in by now: its start form and the forms of the stages it finished.
    `flow` flattened (`tasks.flat_flow`), `done` its stage keys."""
    steps = [t for s in flow["stages"] if s["key"] in done for t in tasks_in(stage_steps(s))]
    keys = [flow["start"]["form"], *(k for t in steps for k in forms_of(t))]
    return form_fields(workflow, keys)


def sample_list_rows(
    workflow: Mapping[str, Any], list_keys: Iterable[str], seed: int
) -> dict[str, list[tuple[dict[str, Any], str]]]:
    """`LIST_ROWS` rows per list, as `lists.checked` takes them: (values, label)."""
    out: dict[str, list[tuple[dict[str, Any], str]]] = {}
    defs = {x["key"]: x for x in workflow.get("lists", [])}
    for key in list_keys:
        columns = defs[key]["columns"]
        rows: list[tuple[dict[str, Any], str]] = []
        for n in range(1, LIST_ROWS + 1):
            rng = preview_mock._rng("sample-list", seed, key, n)
            ctx = preview_mock.Context(preview_mock.place(rng), datetime.now(UTC), n=n)
            raw = {
                c["key"]: preview_mock.value({**c, "type": c.get("type", "text")}, ctx, rng)
                for c in columns
            }
            try:
                row = lists.checked(columns, {k: v for k, v in raw.items() if v is not None})
            except FormInvalid:
                continue  # a column type mock data can't fill: the row is left out
            if row[1] not in {label for _, label in rows}:
                rows.append(row)
        out[key] = rows
    return out


def _picked(
    workflow: Mapping[str, Any], key: str, rows: Mapping[str, list[ListRow]], rng: random.Random
) -> dict[str, Any]:
    """A list-backed field's value picked from its list's rows, with a lookup's fills; {} when it
    has no rows to pick from, or reads another flow's cases."""
    src = lookups.source_of(workflow, key)
    if src is None or src.kind != "list" or not rows.get(src.key):
        return {}
    row_id, values = rng.choice(rows[src.key])
    f = workflow["fields"][key]
    if f["type"] == "lookup":  # as a submit stores a pick (`lookups`)
        label = lookups._found(row_id, values, src.show).label
        fills = {to: values[c] for c, to in src.fills if values.get(c) is not None}
        return {key: {"source": src.name, "id": row_id, "label": label}, **fills}
    text_ = values.get(src.show[0])
    if text_ is None:
        return {}
    return {key: text_ if f["type"] == "select" else [text_]}


def planned_site(
    workflow: Mapping[str, Any],
    flow_key: str,
    mock: preview_mock.MockCase,
    ref: str,
    rows: Mapping[str, list[ListRow]],
) -> imports.Planned:
    """A mock case as an import row: its stage positions as `plan_cases` places a sheet row's, its
    values those of the forms it has passed (no files: a sample has none)."""
    flow = tasks._flow(workflow, flow_key)
    assert flow is not None
    own = imports.flow_stages(workflow, flow_key)
    main = {s.key: s.via or s.key for s in mock.stages}  # a sub-flow's stage runs in its use
    p = imports.Planned(imports.RowPlan(row=mock.n, ref=ref, action="import", outcome=mock.status))
    if mock.status == "open":
        p.plan.stages = list(dict.fromkeys(main[s.key] for s in mock.stages if s.state == "open"))
        p.before, p.done = imports.stage_tokens(own, p.plan.stages)
    elif mock.status == "closed":
        closed = next(main[s.key] for s in mock.stages if s.state == "closed")
        p.plan.stages = [closed]
        p.done = imports._closed_done(own, closed)
        p.before = [f"closed_{closed}_end"]
    else:
        p.done = [s["key"] for s in own]
        p.before = ["completed_end"]
    for k in p.done:
        runs = [s for s in mock.stages if main[s.key] == k]
        starts = [s.started_at for s in runs if s.started_at]
        ends = [s.ended_at for s in runs if s.ended_at]
        if starts or ends:
            p.dates[k] = (
                min(starts).date() if starts else None,
                max(ends).date() if ends else None,
            )
    finished = {s.key for s in mock.stages if s.state == "done"}
    defs = workflow.get("fields", {})
    rng = preview_mock._rng("sample-pick", ref)
    for key in sorted(site_fields(workflow, flow, finished)):
        kind = defs.get(key, {}).get("type")
        if kind in ("lookup", "select", "multi_select") and lookups.source_of(workflow, key):
            p.values |= {k: v for k, v in _picked(workflow, key, rows, rng).items() if k in defs}
        elif kind != "document" and key in mock.values:
            p.values.setdefault(key, mock.values[key])
    return p


def give_people(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    placed: Placed,
    p: imports.Planned,
    mock: preview_mock.MockCase,
    people: Sequence[tasks.Active],
    managers: Mapping[UUID, UUID],
) -> None:
    """Fill the person fields of the forms a sample has passed, and any other field that says who
    does a step still to come (#530), with someone of the cast (`people`) the field may pick; one
    whose manager approves a step (`managers`: person -> theirs) gets someone with one."""
    defs = workflow.get("fields", {})
    lacks = placed.without_holder(p.done, p.values) if p.plan.outcome == "open" else {}
    passed = {s["key"] for s in flow["stages"] if (s.get("via") or s["key"]) in p.done}
    wanted = {k for k in site_fields(workflow, flow, passed) if defs[k]["type"] == "user"}
    for key in lacks:
        if defs[key]["type"] == "user":
            wanted.add(key)
        elif key in mock.values:  # the region that says who approves
            p.values[key] = mock.values[key]
    rules = {k: defs[k].get("pick_from") for k in wanted}
    found = tasks.pickable(flow, wanted, people, rules, p.values)
    ups = tasks.manager_steps(flow)
    rng = preview_mock._rng("sample-person", p.plan.ref)

    def managed(who: str, up: int) -> bool:
        at: UUID | None = UUID(who)
        for _ in range(up):
            at = managers.get(at) if at else None
        return at is not None

    for key in sorted(wanted):
        needs = [up for up, covered in ups.get(key, {}).items() if not covered]
        if fit := [i for i in found[key] if all(managed(i, up) for up in needs)]:
            one = rng.choice(fit)
            p.values[key] = [one] if defs[key].get("multiple") else one


def told_apart(
    workflow: Mapping[str, Any],
    planned: list[imports.Planned],
    rules: Sequence[Rule],
    taken: Mapping[tuple[str, str], str],
) -> None:
    """Made-up values repeat: a sample whose unique value (#481) another sample or a case already
    has gets its own, by its ref in the rule's first text field, or goes without one."""
    defs = workflow.get("fields", {})
    for rule in rules:
        if rule.on_clash != "refuse":
            continue
        used: set[str] = set()
        for p in planned:
            value = fingerprint(rule, p.values)
            if value is None:
                continue
            if value in used or (rule.id, value) in taken:
                words = next((f for f in rule.fields if defs[f]["type"] in TEXTS), None)
                if words is None:
                    p.values.pop(rule.fields[0])
                    continue
                p.values[words] = p.plan.ref
                value = fingerprint(rule, p.values) or value
            used.add(value)


TEXTS = ("text", "textarea")


class SitesIn(BaseModel):
    flow: str
    count: int = Field(20, ge=1, le=50)


async def test_admin(ctx: ClientContext) -> UUID:
    async with ctx.db.connect() as conn:
        found = (
            await conn.execute(
                text(
                    "select id from app.users where rehearsal and is_client_admin"
                    " and status = 'active' order by created_at limit 1"
                )
            )
        ).scalar_one_or_none()
    if found is None:
        raise Conflict("Create the cast first: sample sites are started by its test client admin")
    return found


async def sample_batches(ctx: ClientContext, import_id: UUID | None = None) -> list[Any]:
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select i.id, i.kind, i.target, i.file_name, i.status, i.total, i.imported,"
                " i.skipped, i.failed, i.created_at, coalesce(nullif(u.name, ''), u.email) as by"
                " from app.imports i left join app.users u on u.id = i.created_by"
                " where i.kind = 'cases' and starts_with(i.file_name, :s)"
                " and (cast(:id as uuid) is null or i.id = :id)"
                " order by i.created_at desc limit 50"
            ),
            {"s": SAMPLE, "id": import_id},
        )
        return [imports.PastImport(**r) for r in rows.mappings()]


@routes.get("/clients/{client_id}/rehearsal/sites")
async def list_samples(client_id: UUID, ctx: RehearsalClient) -> list[imports.PastImport]:
    """The sample batches, newest first, with Undo."""
    return await sample_batches(ctx)


@routes.post("/clients/{client_id}/rehearsal/sites", status_code=201)
async def add_samples(client_id: UUID, body: SitesIn, ctx: RehearsalClient) -> imports.PastImport:
    """`count` sample sites of `flow` on the latest release, at mixed stages, started as the test
    client admin through the import path (409 without the cast); the data lists their lookups
    read get sample rows. One batch: the Undo of the import removes it all."""
    admin = await test_admin(ctx)
    async with ctx.db.begin() as conn:
        rel = await imports._release(conn)
        flow = tasks._flow(rel.workflow, body.flow)
        if flow is None or body.flow not in rel.process_keys:
            raise NotFound("No such flow")
        importer = await tasks.person(conn, admin)
        import_id = (
            await conn.execute(
                text(
                    "insert into app.imports (kind, target, file_name, status, total, created_by)"
                    " values ('cases', :t, :n, 'running', :total, :u) returning id"
                ),
                {
                    "t": body.flow,
                    "n": f"{SAMPLE}{body.count} {flow.get('name', body.flow)}",
                    "total": body.count,
                    "u": admin,
                },
            )
        ).scalar_one()
    wf = rel.workflow
    seed = import_id.int % 2**31
    data = preview_mock.dataset(
        ctx.client.slug, wf, seed, datetime.now(UTC).date(), per_flow=body.count
    )
    mocks = sorted((c for c in data.cases if c.flow == body.flow), key=lambda c: c.n)
    used = {k for s in flow["stages"] for k in site_fields(wf, flow, {s["key"]})}
    sources = [lookups.source_of(wf, k) for k in sorted(used)]
    list_keys = sorted({s.key for s in sources if s is not None and s.kind == "list"})
    rows: dict[str, list[ListRow]] = {}
    async with ctx.db.begin() as conn:
        for key, made in sample_list_rows(wf, list_keys, seed).items():
            rows[key] = []
            for values, label in made:
                row_id = (
                    await conn.execute(
                        text(
                            'insert into app.list_rows (list_key, "values", label, updated_by,'
                            " import_id) values (:k, :v, :l, :u, :i) returning id"
                        ).bindparams(bindparam("v", type_=JSONB)),
                        {"k": key, "v": values, "l": label, "u": admin, "i": import_id},
                    )
                ).scalar_one()
                rows[key].append((str(row_id), values))
    short = str(import_id)[:6].upper()
    planned = [planned_site(wf, body.flow, m, f"SAMPLE-{short}-{m.n:02d}", rows) for m in mocks]
    imports.with_formulas(rel.forms, planned)
    binding = rules_for(wf, body.flow)
    if binding:
        async with ctx.db.connect() as conn:
            taken = await imports._taken(conn, planned, binding)
        told_apart(wf, planned, binding, taken)
    async with ctx.db.connect() as conn:
        cast = await tasks.active_people(conn, rehearsal=True)
        bosses = await conn.execute(
            text(
                "select u.id, u.reports_to from app.users u"
                " join app.users m on m.id = u.reports_to and m.status = 'active'"
            )
        )
        managers = {r.id: r.reports_to for r in bosses}
    placed = imports.placed_in(wf, body.flow)
    for p, m in zip(planned, mocks, strict=True):
        give_people(wf, flow, placed, p, m, cast, managers)
    imports.refuse_unheld(wf, placed, planned)
    imported = failed = 0
    errors: list[str] = []
    for p in planned:
        if p.plan.errors:  # nobody in the cast may be picked
            failed += 1
            errors.append(f"Sample {p.plan.row}: {'; '.join(p.plan.errors)}")
            continue
        try:
            await imports.start_imported(ctx, rel, body.flow, importer, p, import_id)
            imported += 1
        except ApiError as e:
            failed += 1
            errors.append(f"Sample {p.plan.row}: {e.detail}")
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.imports set status = 'done', position = total, imported = :i,"
                " failed = :f, errors = :e, finished_at = now() where id = :id"
            ).bindparams(bindparam("e", type_=JSONB)),
            {"i": imported, "f": failed, "e": errors, "id": import_id},
        )
    return (await sample_batches(ctx, import_id))[0]


@routes.post("/clients/{client_id}/rehearsal/sites/{import_id}/undo")
async def undo_samples(client_id: UUID, import_id: UUID, ctx: RehearsalClient) -> lists.Count:
    """The batch's cases gone from the app and the engine, its list rows deactivated: the Sites
    import's Undo, done as the test client admin, whatever was done on them since."""
    if not await sample_batches(ctx, import_id):
        raise NotFound("No such sample batch")
    admin = await test_admin(ctx)
    async with imports.holding(ctx, import_id, "This batch is busy") as within:
        async with within.db.connect() as conn:
            batch = await imports._batch(conn, import_id)
        return lists.Count(count=await imports.undo(within, batch, admin, samples=True))
