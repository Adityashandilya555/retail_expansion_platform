"""Data lists (S3-56): the client admin's master data, such as cost centres, cities or projects.
A list's columns are config in the active release (`workflow.json` `lists`); its rows are data in
`app.list_rows`, so a new row is offered at once, with no publish. Rows are deactivated, never
deleted: a case that picked one keeps showing it. Only client admins read or change rows here;
everyone else sees a row through a lookup's `show` columns (`zm_api.lookups`).
"""

from datetime import date, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import tasks
from zm_api.context import ClientCtx, UserId, client_context
from zm_api.errors import FieldError, FormInvalid, NotFound
from zm_api.lookups import _like, list_rows
from zm_api.people import client_admin

PAGE = 50
"""Rows per page of the Lists page."""


class ColumnOut(BaseModel):
    key: str
    label: str
    type: str


class ListOut(BaseModel):
    key: str
    label: str
    columns: list[ColumnOut]
    active_rows: int


class RowOut(BaseModel):
    id: UUID
    values: dict[str, Any]
    active: bool
    updated_at: datetime


class RowsOut(BaseModel):
    rows: list[RowOut]
    total: int
    page: int
    per_page: int


class RowIn(BaseModel):
    values: dict[str, Any]


class RowPatch(BaseModel):
    values: dict[str, Any] | None = None
    """Replaces every value; leave out to keep them."""
    active: bool | None = None


class Deactivate(BaseModel):
    ids: list[UUID] = Field(min_length=1, max_length=PAGE * 4)
    active: bool = False
    """`true` brings the rows back."""


class Count(BaseModel):
    count: int


async def _list(conn: AsyncConnection, key: str) -> dict[str, Any]:
    """The active release's list `key`; 404 for one it doesn't define."""
    release = await tasks._active(conn)
    found = next((x for x in release.workflow.get("lists", []) if x["key"] == key), None)
    if found is None:
        raise NotFound("No such list")
    return found


def _bad(column: dict[str, Any], value: Any) -> str | None:
    """What is wrong with `value` for the column, or None."""
    kind = column.get("type", "text")
    if kind in {"text", "select"}:
        return None if isinstance(value, str) and len(value) <= 500 else "Enter text"
    if kind in {"number", "currency"}:
        ok = isinstance(value, int | float) and not isinstance(value, bool)
        return None if ok else "Enter a number"
    if kind == "yes_no":
        return None if isinstance(value, bool) else "Yes or no"
    if kind == "date":
        try:
            date.fromisoformat(value)
        except (TypeError, ValueError):
            return "Enter a date as YYYY-MM-DD"
        return None
    # user: a person's id
    try:
        UUID(str(value))
    except ValueError:
        return "Pick someone"
    return None


def checked(columns: list[dict[str, Any]], values: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """`values` without blanks, and the row's search text; 422 for an unknown column or a value
    that doesn't fit its column's type."""
    by_key = {c["key"]: c for c in columns}
    errors = [
        FieldError(path=f"/values/{k}", message="Not a column of this list")
        for k in values
        if k not in by_key
    ]
    kept = {k: v for k, v in values.items() if k in by_key and v not in (None, "")}
    for k, v in kept.items():
        if problem := _bad(by_key[k], v):
            errors.append(FieldError(path=f"/values/{k}", message=problem))
    if not kept and not errors:
        errors.append(FieldError(path="/values", message="Fill at least one column"))
    if errors:
        raise FormInvalid(errors)
    label = " ".join(str(kept[c["key"]]) for c in columns if c["key"] in kept)
    return kept, label


routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)


@routes.get("/lists")
async def get_lists(ctx: ClientCtx) -> list[ListOut]:
    """The active release's lists, with how many rows each offers."""
    async with ctx.db.connect() as conn:
        release = await tasks._active(conn)
        counts = dict(
            (
                await conn.execute(
                    text(
                        "select list_key, count(*) from app.list_rows where active"
                        " group by list_key"
                    )
                )
            ).all()
        )
    return [
        ListOut(
            key=x["key"],
            label=x["label"],
            columns=[
                ColumnOut(key=c["key"], label=c["label"], type=c.get("type", "text"))
                for c in x["columns"]
            ],
            active_rows=counts.get(x["key"], 0),
        )
        for x in release.workflow.get("lists", [])
    ]


@routes.get("/lists/{key}/rows")
async def get_rows(
    key: str,
    ctx: ClientCtx,
    page: Annotated[int, Query(ge=1)] = 1,
    q: str = "",
    inactive: bool = False,
) -> RowsOut:
    """A page of the list's rows (50), in label order: its active rows, or its deactivated ones."""
    async with ctx.db.connect() as conn:
        await _list(conn, key)
        params: dict[str, Any] = {"k": key, "a": not inactive}
        where = "list_key = :k and active = :a"
        if q.strip():
            where += " and lower(label) like :p"
            params["p"] = f"%{_like(q.strip().lower())}%"
        total = (
            await conn.execute(text(f"select count(*) from app.list_rows where {where}"), params)
        ).scalar_one()
        rows = await conn.execute(
            text(
                'select id, "values", active, updated_at from app.list_rows'
                f" where {where} order by lower(label), id limit :n offset :o"
            ),
            params | {"n": PAGE, "o": (page - 1) * PAGE},
        )
        out = [RowOut(**r._mapping) for r in rows]
    return RowsOut(rows=out, total=total, page=page, per_page=PAGE)


async def _save(conn: AsyncConnection, sql: str, params: dict[str, Any]) -> RowOut:
    row = (
        await conn.execute(text(sql).bindparams(bindparam("v", type_=JSONB)), params)
    ).one_or_none()
    if row is None:
        raise NotFound("No such row")
    return RowOut(**row._mapping)


@routes.post("/lists/{key}/rows", status_code=201)
async def add_row(key: str, body: RowIn, ctx: ClientCtx, uid: UserId) -> RowOut:
    async with ctx.db.begin() as conn:
        values, label = checked((await _list(conn, key))["columns"], body.values)
        return await _save(
            conn,
            'insert into app.list_rows (list_key, "values", label, updated_by)'
            ' values (:k, :v, :l, :u) returning id, "values", active, updated_at',
            {"k": key, "v": values, "l": label, "u": uid},
        )


@routes.patch("/lists/{key}/rows/{row_id}")
async def update_row(key: str, row_id: UUID, body: RowPatch, ctx: ClientCtx, uid: UserId) -> RowOut:
    """Change a row's values (every value, replaced) or bring it back. A case that picked it keeps
    the values it copied then; "Current values" on the case shows the new ones."""
    async with ctx.db.begin() as conn:
        columns = (await _list(conn, key))["columns"]
        sets = ["updated_by = :u", "updated_at = now()"]
        params: dict[str, Any] = {"k": key, "id": row_id, "u": uid, "v": None}
        if body.values is not None:
            params["v"], params["l"] = checked(columns, body.values)
            sets += ['"values" = :v', "label = :l"]
        if body.active is not None:
            sets.append("active = :a")
            params["a"] = body.active
        return await _save(
            conn,
            f"update app.list_rows set {', '.join(sets)} where id = :id and list_key = :k"
            ' returning id, "values", active, updated_at',
            params,
        )


@routes.post("/lists/{key}/deactivate")
async def deactivate(key: str, body: Deactivate, ctx: ClientCtx, uid: UserId) -> Count:
    """Deactivate the rows picked on the Lists page together (or, with `active`, bring them
    back): exactly those of this list, never another's."""
    async with ctx.db.begin() as conn:
        await _list(conn, key)
        done = await conn.execute(
            text(
                "update app.list_rows set active = :a, updated_by = :u, updated_at = now()"
                " where list_key = :k and id = any(:ids) and active <> :a"
            ),
            {"k": key, "ids": body.ids, "a": body.active, "u": uid},
        )
    return Count(count=done.rowcount)


__all__ = ["checked", "list_rows", "routes"]
