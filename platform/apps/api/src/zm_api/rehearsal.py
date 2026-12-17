"""The rehearsal cast (#359): test people for a client that isn't live yet.

`POST /owner/clients/{id}/rehearsal/cast` makes one member per persona the preview knows
(`preview.people_of`: each department level, each region approver, each role holder), seeded with
the client's test password (#358) and mirrored into its Operaton by `users.seed_users`; managers
are the next level up in the department, and the first top-level "admin" persona is the test
client admin. Each member's email comes from its persona, so running it again creates nobody.
Every route is a 409 unless the client's stage is `rehearsal`.
"""

import re
from collections.abc import Mapping
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends
from pydantic import BaseModel
from sqlalchemy import text

from zm_api import people, preview, release
from zm_api.context import ClientContext, Preview, owner_router
from zm_api.drafts import owner_client
from zm_api.errors import Conflict, FieldError, UnprocessableContent
from zm_api.people import Name, UserOut
from zm_api.users import seed_users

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
    """`seed_users` rows, one per persona."""
    departments = {d["key"]: d for d in workflow["org"]["departments"]}

    def email(p: Preview) -> str:
        return email_of(slug, p.department, f"l{p.level}", p.region, p.role)

    def above(department: str, level: int) -> int | None:
        return min(
            (lv["n"] for lv in departments[department]["levels"] if lv["n"] > level), default=None
        )

    def top(p: Preview) -> bool:
        return p.region is None and p.role is None and above(p.department, p.level) is None

    found = preview.people_of(workflow)
    tops = [p for p in found if top(p)]
    named = [p for p in tops if "admin" in _level_name(departments, p).lower()]
    admin = (named or tops)[0]
    return [
        {
            "email": email(p),
            "name": p.label,
            "department": p.department,
            "level": p.level,
            "region": p.region,
            "role": p.role,
            "reports_to": email(Preview(p.department, up, ""))
            if (up := above(p.department, p.level)) is not None
            else None,
            "admin": p is admin,
        }
        for p in found
    ]


def _level_name(departments: Mapping[str, Any], p: Preview) -> str:
    return next(
        lv.get("name", "") for lv in departments[p.department]["levels"] if lv["n"] == p.level
    )


async def members(ctx: ClientContext) -> list[UserOut]:
    async with ctx.db.connect() as conn:
        return await people._users(conn, "u.rehearsal")


routes = owner_router()


@routes.post("/clients/{client_id}/rehearsal/cast")
async def create_cast(client_id: UUID, ctx: RehearsalClient) -> list[UserOut]:
    """One rehearsal member per persona of the draft, with the test password (409 until set);
    again, it creates nobody new. Answers every member. 422 when the draft can't be published."""
    password = people.rehearsal_password(ctx.client)
    workflow = (await preview.draft_release(ctx)).workflow
    await seed_users(ctx, cast_of(ctx.client.slug, workflow), password=password, rehearsal=True)
    return await members(ctx)


@routes.get("/clients/{client_id}/rehearsal/members")
async def list_members(client_id: UUID, ctx: RehearsalClient) -> list[UserOut]:
    """The rehearsal's people, by name."""
    return await members(ctx)


class MemberIn(BaseModel):
    name: Name
    department: str
    level: int
    role: str | None = None
    """A key of the draft's `org.roles`."""
    region: str | None = None
    """A key of the draft's `org.regions`."""
    manager: UUID | None = None
    """Another rehearsal member."""
    admin: bool = False
    """A test client admin too (the cast makes one; the owner may add more)."""


@routes.post("/clients/{client_id}/rehearsal/members", status_code=201)
async def add_member(client_id: UUID, body: MemberIn, ctx: RehearsalClient) -> UserOut:
    """One more rehearsal member, checked against the draft (422); the email comes from the name
    (409 when someone has it)."""
    password = people.rehearsal_password(ctx.client)
    org = (await preview.draft_release(ctx)).workflow["org"]
    department = next((d for d in org["departments"] if d["key"] == body.department), None)
    errors = []
    if department is None:
        errors.append(FieldError(path="/department", message="The draft has no such department"))
    elif body.level not in {lv["n"] for lv in department["levels"]}:
        errors.append(FieldError(path="/level", message="The department has no such level"))
    if body.role and body.role not in {r["key"] for r in org.get("roles", [])}:
        errors.append(FieldError(path="/role", message="The draft has no such role"))
    if body.region and body.region not in {r["key"] for r in org.get("regions", [])}:
        errors.append(FieldError(path="/region", message="The draft has no such region"))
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
    row = {**body.model_dump(exclude={"manager"}), "email": email, "reports_to": manager}
    try:  # the insert decides: two adds of one name at once give one 201 and one 409
        [seeded] = await seed_users(ctx, [row], password=password, rehearsal=True, only_new=True)
    except Conflict:
        raise Conflict(
            "Email taken",
            errors=[FieldError(path="/name", message=f"{email} is taken: pick another name")],
        ) from None
    async with ctx.db.connect() as conn:
        return (await people._users(conn, "u.id = :id", id=seeded.id))[0]


@routes.get("/clients/{client_id}/release/preview")
async def release_preview(client_id: UUID, ctx: RehearsalClient) -> release.ReleasePreview:
    """What Release (issue 363) removes: the console's confirmation shows it."""
    return await release.preview(ctx)
