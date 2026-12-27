"""The client admin's Limits page (issue 494): what each limit is, and a change with its reason."""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import text

from zm_api import limits, releases
from zm_api.context import ClientCtx, UserId, client_context
from zm_api.errors import Conflict, FieldError, FormInvalid, NotFound
from zm_api.people import client_admin

SHOWN = 100
"""The changes the page lists, newest first."""


class LimitOut(BaseModel):
    key: str
    label: str
    help: str | None
    type: Literal["number", "currency", "percent"]
    value: float
    """In force now: what a case that starts takes."""
    published: float
    """The one the platform owner published."""
    changed: bool
    """An admin's own value is set, which a later publish leaves: also when it is the published one
    now, or out of its bounds."""
    min: float | None
    max: float | None


class LimitChangeOut(BaseModel):
    id: int
    key: str
    label: str
    """The limit's name now, or its key when the active release has it no more."""
    old: float
    new: float | None
    """Null: back to the published one."""
    reason: str | None
    by_name: str | None
    at: datetime


class LimitsOut(BaseModel):
    limits: list[LimitOut]
    changes: list[LimitChangeOut]


class LimitIn(BaseModel):
    value: Annotated[float, Field(allow_inf_nan=False)] | None
    """Null: the published one again."""
    seen: Annotated[float, Field(allow_inf_nan=False)]
    """The value the page showed: 409 when someone changed it since."""
    reason: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
        | None
    ) = None


routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)


async def _found(conn: Any) -> tuple[dict[str, Any], dict[str, float | int], set[str]]:
    """The active release's limits, what each is now, and those with an admin's own value."""
    release = await releases.active_release(conn)
    found = (release.workflow.get("limits") if release else None) or {}
    own = {k: v for k, v in (await limits.changed(conn, found)).items() if v is not None}
    return found, {k: limits.in_force(x, own.get(k)) for k, x in found.items()}, set(own)


@routes.get("/limits")
async def get_limits(ctx: ClientCtx) -> LimitsOut:
    async with ctx.db.connect() as conn:
        found, now, own = await _found(conn)
        rows = await conn.execute(
            text(
                "select c.id, c.key, c.old, c.new, c.reason, c.at, u.name as by_name"
                " from app.limit_changes c left join app.users u on u.id = c.changed_by"
                " order by c.id desc limit :n"
            ),
            {"n": SHOWN},
        )
        changes = [
            LimitChangeOut(**r._mapping, label=found.get(r.key, {}).get("label", r.key))
            for r in rows
        ]
    return LimitsOut(
        limits=[
            LimitOut(
                key=k,
                label=x["label"],
                help=x.get("help"),
                type=x.get("type", "number"),
                value=now[k],
                published=x["value"],
                changed=k in own,
                min=x.get("min"),
                max=x.get("max"),
            )
            for k, x in found.items()
        ],
        changes=changes,
    )


@routes.put("/limits/{key}", status_code=204)
async def change_limit(key: str, body: LimitIn, ctx: ClientCtx, user_id: UserId) -> None:
    """Change a limit for the cases that start from now on; those that run keep theirs."""
    async with ctx.db.begin() as conn:
        # one change of a limit at a time, so each is logged from the value it replaced
        await conn.execute(
            text("select pg_advisory_xact_lock(hashtextextended('zm_limit:' || :k, 0))"), {"k": key}
        )
        found, now, own = await _found(conn)
        if key not in found:
            raise NotFound("No such limit")
        if now[key] != body.seen:
            raise Conflict("Someone changed this limit meanwhile: look at it again")
        low, high = found[key].get("min"), found[key].get("max")
        if body.value is not None:
            if low is not None and body.value < low:
                raise FormInvalid([FieldError(path="/value", message=f"At least {low}")])
            if high is not None and body.value > high:
                raise FormInvalid([FieldError(path="/value", message=f"At most {high}")])
        # back to the published one counts also when both are the same now: the next publish differs
        if key not in own if body.value is None else body.value == now[key]:
            raise FormInvalid([FieldError(path="/value", message="It is this already")])
        await conn.execute(
            text(
                "insert into app.limit_changes (key, old, new, reason, changed_by)"
                " values (:k, :o, :n, :r, :u)"
            ),
            {"k": key, "o": now[key], "n": body.value, "r": body.reason, "u": user_id},
        )


__all__ = ["routes"]
