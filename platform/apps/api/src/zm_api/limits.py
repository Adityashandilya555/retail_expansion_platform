"""Limits a client admin may change with no publish (issue 494), e.g. from which amount the CFO
approves too. The platform owner marks them in the draft (`limits`), with the value it starts at and
the bounds a change stays between; a rule compares with `{limit: <key>}`.

A change is one row of `app.limit_changes`, never edited: the last one of a limit is in force, and
all of them are its history. Every case takes the limits in force as it starts (`at_start`) and
keeps them: the engine holds them as `zm_limit__<key>`, so a change never moves the goalposts of a
case half-way. A case that gets its first limits by a move to a release that has them takes those in
force then."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.context import ClientContext
from zm_schema.conditions import limit_var


def number(x: Any) -> float | int:
    """A `numeric` as JSON has it: whole ones without a fraction."""
    if isinstance(x, Decimal):
        return int(x) if x == x.to_integral_value() else float(x)
    found: float | int = x
    return found


def in_force(limit: Mapping[str, Any], changed: Any) -> float | int:
    """What `limit` is now: `changed`, an admin's last value (None: none, or back to the published
    one), unless a later publish put it out of bounds."""
    published = number(limit["value"])
    if changed is None:
        return published
    value, low, high = number(changed), limit.get("min"), limit.get("max")
    if (low is not None and value < low) or (high is not None and value > high):
        return published
    return value


async def changed(conn: AsyncConnection, limits: Mapping[str, Any]) -> dict[str, Any]:
    """The last change of each of `limits`: an admin's value, or None: the published one again."""
    if not limits:
        return {}
    rows = await conn.execute(
        text(
            "select distinct on (key) key, new from app.limit_changes where key = any(:k)"
            " order by key, id desc"
        ),
        {"k": sorted(limits)},
    )
    return {r.key: r.new for r in rows}


async def current(conn: AsyncConnection, workflow: Mapping[str, Any]) -> dict[str, float | int]:
    """Each limit of the release in force now, by the variable a case holds it in."""
    limits: Mapping[str, Any] = workflow.get("limits") or {}
    own = await changed(conn, limits)
    return {limit_var(k): in_force(x, own.get(k)) for k, x in limits.items()}


async def at_start(ctx: ClientContext, workflow: Mapping[str, Any]) -> dict[str, float | int]:
    """`current`, for a case that starts; nothing is read for a release without limits."""
    if not workflow.get("limits"):
        return {}
    async with ctx.db.connect() as conn:
        return await current(conn, workflow)
