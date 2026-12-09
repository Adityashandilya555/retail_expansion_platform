"""Lookups (S3-56): a form field that picks an existing record, a row of one of the client's data
lists or a case of another flow, and copies some of its values into the form.

- The picker searches on the server (`GET /app/lookups/{form_key}/{field}?q=&cursor=`) and pages
  its results. It answers with the field's `show` columns only, whoever asks: a BD user picks a
  vendor without seeing its bank account, even one whose case they may not open.
- At submit the API checks the pick against its source (an active row, or a case of the flow in
  one of the field's states that passes its `where`), sets the pick's `label` itself, and copies
  each `fills` value into its target field when the sender's form shows that field (#56). The
  copies are ordinary case values: a snapshot, so a case keeps the bank account it was approved
  with. A pick the case already holds is kept even after its row is deactivated.
- A `select` or `multi_select` with `options_from` offers a list's active rows by their label
  column, which is what it stores: the same route answers them, and the submit checks them.
"""

import base64
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import tasks
from zm_api.context import ClientContext, ClientCtx, UserId, client_router
from zm_api.errors import FieldError, FormInvalid, NotFound
from zm_schema.conditions import evaluate
from zm_schema.models import Condition

PICK = 20
"""Results per picker page."""
OPTIONS = 500
"""The most rows a list-backed select offers (a longer list wants a lookup field)."""
STATES = {"open", "completed", "closed"}
_condition = TypeAdapter(Condition)


@dataclass(frozen=True)
class Source:
    """What a lookup or list-backed select field picks from, as the release's workflow says."""

    kind: Literal["list", "flow"]
    key: str
    show: tuple[str, ...]
    fills: tuple[tuple[str, str], ...] = ()
    status: tuple[str, ...] = ()
    where: dict[str, Any] | None = None

    @property
    def name(self) -> str:
        return f"{self.kind}:{self.key}"


def source_of(workflow: Mapping[str, Any], field: str) -> Source | None:
    """The field's source: a lookup's, or a list-backed select's (its label column shown)."""
    f = workflow.get("fields", {}).get(field) or {}
    if f.get("type") == "lookup" and (src := f.get("source")):
        fills = tuple((x["from"], x["to"]) for x in f.get("fills", []))
        if "list" in src:
            return Source("list", src["list"], tuple(f.get("show", [])), fills)
        return Source(
            "flow",
            src["flow"],
            tuple(f.get("show", [])),
            fills,
            tuple(src.get("status") or ("open", "completed")),
            src.get("where"),
        )
    if f.get("type") in {"select", "multi_select"} and (of := f.get("options_from")):
        return Source("list", of["list"], (of["label"],))
    return None


@dataclass(frozen=True)
class Found:
    """One record a lookup may pick: its id (a row id or a case code), its label (its first
    `show` column), its `show` columns and every value the fills read."""

    id: str
    label: str
    columns: dict[str, Any]
    values: dict[str, Any]
    sort: str = ""
    """Its place in the picker's order, for the next page's cursor."""


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, dict):
        return str(value.get("label") or value.get("text") or "")
    return str(value)


def _found(id_: str, values: Mapping[str, Any], show: Iterable[str], sort: str = "") -> Found:
    show = list(show)
    columns = {c: values.get(c) for c in show}
    label = _text(columns.get(show[0])) if show else id_
    return Found(id_, label, columns, dict(values), sort)


def _cursor(sort: str, id_: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([sort, id_]).encode()).decode()


def _after(cursor: str | None) -> tuple[str, str] | None:
    if not cursor:
        return None
    try:
        sort, id_ = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return str(sort), str(id_)
    except (ValueError, TypeError):
        return None


async def list_rows(
    conn: AsyncConnection,
    key: str,
    *,
    q: str = "",
    after: tuple[str, str] | None = None,
    limit: int = PICK,
    ids: Iterable[str] | None = None,
    active: bool | None = True,
) -> list[dict[str, Any]]:
    """Rows of list `key` in label order: those matching `q` (anywhere in the row's text) after
    the `after` cursor, or the `ids` asked for."""
    where = ["list_key = :k"]
    params: dict[str, Any] = {"k": key, "n": limit}
    if active is not None:
        where.append("active = :a")
        params["a"] = active
    if q.strip():
        where.append("lower(label) like :p")
        params["p"] = f"%{_like(q.strip().lower())}%"
    if after is not None:
        where.append("(lower(label), id::text) > (:al, :ai)")
        params |= {"al": after[0], "ai": after[1]}
    if ids is not None:
        valid = [i for i in ids if _uuid(i)]
        where.append("id = any(cast(:ids as uuid[]))")
        params["ids"] = valid
    rows = await conn.execute(
        text(
            'select id::text as id, "values", label, active, updated_at from app.list_rows'
            f" where {' and '.join(where)} order by lower(label), id limit :n"
        ),
        params,
    )
    return [dict(r._mapping) for r in rows]


def _like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


async def _latest(conn: AsyncConnection, case_ids: list[UUID]) -> dict[UUID, dict[str, Any]]:
    """Each case's latest value of every field it recorded."""
    out: dict[UUID, dict[str, Any]] = {c: {} for c in case_ids}
    rows = await conn.execute(
        text(
            "select distinct on (case_id, field) case_id, field, value from app.case_values"
            " where case_id = any(:c) order by case_id, field, at desc, id desc"
        ),
        {"c": case_ids},
    )
    for r in rows:
        out[r.case_id][r.field] = r.value
    return out


def _passes(src: Source, values: Mapping[str, Any], workflow: Mapping[str, Any]) -> bool:
    if src.where is None:
        return True
    types = {k: f.get("type", "text") for k, f in workflow.get("fields", {}).items()}
    try:
        return evaluate(_condition.validate_python(src.where), values, types)
    except ValueError:
        return False


async def flow_cases(
    conn: AsyncConnection,
    src: Source,
    workflow: Mapping[str, Any],
    *,
    q: str = "",
    after: tuple[str, str] | None = None,
    limit: int = PICK,
    codes: Iterable[str] | None = None,
) -> list[Found]:
    """Cases of `src`'s flow in one of its states that pass its `where`, in label order: those
    matching `q` (their code or label) after the cursor, or the `codes` asked for."""
    label = src.show[0] if src.show else "code"
    params: dict[str, Any] = {"f": src.key, "s": list(src.status), "lf": label}
    where = ["s.state = any(:s)"]
    if codes is not None:
        where.append("c.code = any(:codes)")
        params["codes"] = list(codes)
    if q.strip():
        where.append("(lower(c.code) like :p or lower(coalesce(l.value #>> '{}', '')) like :p)")
        params["p"] = f"%{_like(q.strip().lower())}%"
    sort = "c.code" if label == "code" else "lower(coalesce(l.value #>> '{}', ''))"
    if after is not None:
        where.append(f"({sort}, c.code) > (:al, :ai)")
        params |= {"al": after[0], "ai": after[1]}
    found: list[Found] = []
    # `where` is checked here, over each case's values: read a page at a time until one fills
    offset = 0
    while len(found) < limit:
        rows = (
            await conn.execute(
                text(
                    f"select c.id, c.code, {sort} as sort from app.case_states(:f) s"
                    " join app.cases c on c.id = s.case_id"
                    " left join lateral (select value from app.case_values v where v.case_id = c.id"
                    " and v.field = :lf order by v.at desc, v.id desc limit 1) l on true"
                    f" where {' and '.join(where)} order by {sort}, c.code"
                    " limit :n offset :o"
                ),
                params | {"n": limit * 2, "o": offset},
            )
        ).all()
        if not rows:
            break
        latest = await _latest(conn, [r.id for r in rows])
        for r in rows:
            values = {**latest[r.id], "code": r.code}
            if _passes(src, values, workflow):
                found.append(_found(r.code, values, src.show, r.sort))
                if len(found) == limit:
                    break
        offset += len(rows)
    return found


class Pick(BaseModel):
    id: str
    label: str
    columns: dict[str, Any]
    """The field's `show` columns only."""


class Picks(BaseModel):
    items: list[Pick]
    next_cursor: str | None


def _form_props(release: Any, form_key: str) -> dict[str, Any]:
    form = release.forms.get(form_key)
    if form is None:
        raise NotFound("No such form")
    return form["schema"].get("properties", {})


async def search(
    ctx: ClientContext, form_key: str, field: str, q: str = "", cursor: str | None = None
) -> Picks:
    """A page of what the field may pick (`q` searches; `cursor` is the last page's)."""
    async with ctx.db.connect() as conn:
        release = await tasks._active(conn)
        if field not in _form_props(release, form_key):
            raise NotFound("No such field on this form")
        src = source_of(release.workflow, field)
        if src is None:
            raise NotFound("This field picks from nothing")
        after = _after(cursor)
        limit = OPTIONS if src.kind == "list" and _is_select(release.workflow, field) else PICK
        if src.kind == "list" and limit == OPTIONS:  # a select's options: its label is its value
            rows = await list_rows(conn, src.key, q=q, after=after, limit=limit + 1)
            items = [_option(r, src) for r in rows]
        elif src.kind == "list":
            rows = await list_rows(conn, src.key, q=q, after=after, limit=limit + 1)
            items = [_found(r["id"], r["values"], src.show, r["label"].lower()) for r in rows]
        else:
            items = await flow_cases(conn, src, release.workflow, q=q, after=after, limit=limit + 1)
    more = len(items) > limit
    items = items[:limit]
    return Picks(
        items=[Pick(id=i.id, label=i.label, columns=i.columns) for i in items],
        next_cursor=_cursor(items[-1].sort, items[-1].id) if more else None,
    )


def _option(row: Mapping[str, Any], src: Source) -> Found:
    """A list row as a select's option: its label column is both its id and its label."""
    found = _found(row["id"], row["values"], src.show, row["label"].lower())
    return Found(found.label, found.label, found.columns, found.values, found.sort)


async def _options(conn: AsyncConnection, src: Source, wanted: list[str]) -> set[str]:
    """Which of `wanted` a list-backed select offers now: its active rows' labels."""
    rows = await list_rows(conn, src.key, limit=OPTIONS)
    offered = {_option(r, src).id for r in rows}
    return {w for w in wanted if w in offered}


def _is_select(workflow: Mapping[str, Any], field: str) -> bool:
    return workflow.get("fields", {}).get(field, {}).get("type") in {"select", "multi_select"}


async def _records(
    conn: AsyncConnection, src: Source, workflow: Mapping[str, Any], ids: list[str]
) -> dict[str, Found]:
    """The records `ids` name that the field may pick now."""
    if not ids:
        return {}
    if src.kind == "list":
        rows = await list_rows(conn, src.key, ids=ids, limit=len(ids))
        return {r["id"]: _found(r["id"], r["values"], src.show) for r in rows}
    found = await flow_cases(conn, src, workflow, codes=ids, limit=len(ids))
    return {f.id: f for f in found}


def _ids(value: Any, select: bool) -> list[str]:
    if value in (None, "", []):
        return []
    if select:
        items = value if isinstance(value, list) else [value]
        return [v for v in items if isinstance(v, str)]
    return [value["id"]] if isinstance(value, dict) and isinstance(value.get("id"), str) else []


async def apply(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    props: Mapping[str, Any],
    values: Mapping[str, Any],
    case_id: UUID | None = None,
) -> dict[str, Any]:
    """`values` with each lookup's pick checked against its source and its label set, and its
    fills copied into the fields of `props` (the sender's form): 422 for a pick its source
    doesn't offer. A pick `case_id` already holds stays valid when its row is no longer offered.
    A malformed value is left for the schema to refuse."""
    out = dict(values)
    errors: list[FieldError] = []
    fields = [f for f in props if source_of(workflow, f) is not None]
    if not fields:
        return out
    async with ctx.db.connect() as conn:
        held: dict[str, Any] = {}
        if case_id is not None:
            held = (await _latest(conn, [case_id]))[case_id]
        for field in fields:
            src = source_of(workflow, field)
            assert src is not None
            select = _is_select(workflow, field)
            ids = _ids(values.get(field), select)
            if not ids:
                continue
            if select:
                found: Mapping[str, Any] = dict.fromkeys(await _options(conn, src, ids))
            else:
                found = await _records(conn, src, workflow, ids)
            kept = set(_ids(held.get(field), select))
            missing = [i for i in ids if i not in found and i not in kept]
            if missing:
                errors.append(FieldError(path=f"/{field}", message="Pick one from the list"))
                continue
            if select:
                continue
            pick = found.get(ids[0])
            if pick is None:  # the case's own earlier pick: kept as it was, fills and all
                out[field] = held[field]
                continue
            out[field] = {"source": src.name, "id": pick.id, "label": pick.label}
            for frm, to in src.fills:
                if to in props:  # a field the sender's form hides keeps its value (#56)
                    out[to] = pick.values.get(frm)
    if errors:
        raise FormInvalid(errors)
    return out


class Current(BaseModel):
    columns: dict[str, Any]
    """The picked record's `show` columns as they are now; empty when it is gone."""
    may_open: bool
    """A case the viewer may open (its code is the pick's id); false for a list row."""


async def current(ctx: ClientContext, user_id: UUID, field: str, id_: str) -> Current:
    """The record a case picked, as it is now: its `show` columns, and whether the viewer may
    open it (a case)."""
    async with ctx.db.connect() as conn:
        release = await tasks._active(conn)
        src = source_of(release.workflow, field)
        if src is None or _is_select(release.workflow, field):
            raise NotFound("This field picks from nothing")
        if src.kind == "list":
            rows = await list_rows(conn, src.key, ids=[id_], limit=1, active=None)
            if not rows:
                return Current(columns={}, may_open=False)
            return Current(columns=_found(id_, rows[0]["values"], src.show).columns, may_open=False)
        case = (await tasks._cases_by_code(conn, [id_])).get(id_)
        if case is None or case.flow != src.key:
            return Current(columns={}, may_open=False)
        values = {**(await _latest(conn, [case.id]))[case.id], "code": case.code}
        me = await tasks.person(conn, user_id)
    from zm_api import cases  # cases imports tasks, which imports this module

    may_open = await cases.visible(ctx, user_id, case, me.levels)
    return Current(columns=_found(id_, values, src.show).columns, may_open=may_open)


routes = client_router()


@routes.get("/lookups/{form_key}/{field}")
async def get_picks(
    form_key: str, field: str, ctx: ClientCtx, q: str = "", cursor: str | None = None
) -> Picks:
    """What a lookup (or a list-backed select) on the form may pick: its `show` columns only."""
    return await search(ctx, form_key, field, q[:100], cursor)


@routes.get("/lookups/{field}/current/{record_id}")
async def get_current(field: str, record_id: str, ctx: ClientCtx, uid: UserId) -> Current:
    """A picked record as it is now, beside the case's snapshot."""
    return await current(ctx, uid, field, record_id)
