"""Lookups (S3-56): a form field that picks an existing record, a row of one of the client's data
lists or a case of another flow, and copies some of its values into the form.

- The picker searches on the server (`GET /app/lookups/{form_key}/{field}?q=&cursor=`) and pages
  its results. It answers with the field's `show` columns only, whoever asks, and `q` matches
  those columns only: a BD user picks a vendor without seeing its bank account, even one whose
  case they may not open, and can't find vendors by it either (S3-56 review).
- Only a form the asker may fill answers (S3-56 review): a start form of a flow they may start,
  on the active release, or the form of an open task they may submit (`task_id`), on that task's
  own release; and only a field that form shows them (#56). Anything else is 404.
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
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import tasks
from zm_api.context import ClientContext, ClientCtx, UserId, client_router
from zm_api.errors import FieldError, Forbidden, FormInvalid, NotFound
from zm_schema.conditions import evaluate
from zm_schema.models import Condition

PICK = 20
"""Results per picker page."""
OPTIONS = 500
"""The most rows a list-backed select offers (a longer list wants a lookup field)."""
SCAN = 2000
"""The most cases one picker page reads while a lookup's `where` filters them (it is checked over
each case's values, here): past that the page ends short, and a narrower `q` finds the rest."""
ENDING_SQL = """case
  when cs.v = 'completed' then 'completed'
  when cs.v in ('withdrawn', 'closing') then 'withdrawn'
  when starts_with(cs.v, 'clos') then 'closed'
  when starts_with(cs.v, 'reject') then 'rejected'
  else 'open'
end"""
"""How a case stands, archived or not, from the `case_status` variable of its
main process as `cases.case_status` reads it: `completed`; `withdrawn` (its own state, as on the
cases list; `closing` alone is a withdraw's cleanup still running); `closed:<stage>` and
`closing:<stage>` (a close, its cleanup running) are `closed`; `rejected:<stage>` and
`rejecting:<stage>` `rejected` (issue 552); anything else, running, `open`.
Not the history's `state_`: a case closed or withdrawn ends at an end event, which Operaton
records as `COMPLETED` too."""
STATE_SQL = f"case when c.archived_at is not null then 'archived' else {ENDING_SQL} end"
"""A case's state for a lookup's `status` (S3-56 review): `ENDING_SQL`, or `archived` (issue 555),
which no lookup offers."""
CASE_STATUS_SQL = (
    "left join lateral (select v.text_ as v from operaton.act_hi_varinst v"
    " where v.proc_inst_id_ = c.process_instance_id and v.name_ = 'case_status'"
    " order by (v.execution_id_ = v.proc_inst_id_) desc, v.create_time_ desc limit 1) cs on true"
)
"""The case's `case_status`, as `cs.v` (null before the engine has set one: open)."""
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
    search: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Rows of list `key` in label order: those matching `q` after the `after` cursor, or the
    `ids` asked for. `q` matches anywhere in the `search` columns' values, or anywhere in the
    row's text when None: a lookup searches only what it shows (S3-56 review)."""
    where = ["list_key = :k"]
    params: dict[str, Any] = {"k": key, "n": limit}
    if active is not None:
        where.append("active = :a")
        params["a"] = active
    if q.strip():
        params["p"] = f"%{_like(q.strip().lower())}%"
        if search is None:
            where.append("lower(label) like :p")
        else:
            cols = [
                f"lower(coalesce(\"values\" ->> :s{i}, '')) like :p" for i in range(len(search))
            ]
            where.append(f"({' or '.join(cols) or 'false'})")
            params |= {f"s{i}": c for i, c in enumerate(search)}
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
    matching `q` (their code or label) after the cursor, or the `codes` asked for. One query over
    `app.cases (flow_key, code)` with the state, the codes and the cursor in SQL (S3-56 review);
    only `where` is checked here, a page at a time, at most `SCAN` cases."""
    label = src.show[0] if src.show else "code"
    params: dict[str, Any] = {"f": src.key, "s": list(src.status), "lf": label}
    where = ["c.flow_key = :f", "c.junked_at is null", f"({STATE_SQL}) = any(:s)"]
    if codes is not None:
        where.append("c.code = any(:codes)")
        params["codes"] = sorted(set(codes))
    if q.strip():
        where.append("(lower(c.code) like :p or lower(coalesce(l.value #>> '{}', '')) like :p)")
        params["p"] = f"%{_like(q.strip().lower())}%"
    sort = "c.code" if label == "code" else "lower(coalesce(l.value #>> '{}', ''))"
    if after is not None:
        where.append(f"({sort}, c.code) > (:al, :ai)")
        params |= {"al": after[0], "ai": after[1]}
    found: list[Found] = []
    page = limit if src.where is None else max(limit * 2, 100)
    offset = 0
    while len(found) < limit and offset < SCAN:
        rows = (
            await conn.execute(
                text(
                    f"select c.id, c.code, {sort} as sort from app.cases c {CASE_STATUS_SQL}"
                    " left join lateral (select value from app.case_values v where v.case_id = c.id"
                    " and v.field = :lf order by v.at desc, v.id desc limit 1) l on true"
                    f" where {' and '.join(where)} order by {sort}, c.code"
                    " limit :n offset :o"
                ),
                params | {"n": page, "o": offset},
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
        if len(rows) < page:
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


async def _fillable(
    ctx: ClientContext, user_id: UUID, form_key: str, task_id: str | None
) -> tuple[Mapping[str, Any], dict[str, Any]]:
    """The workflow and the form's fields as the user may fill them (S3-56 review): the start
    form of a flow they may start, on the active release, or the form of an open task they may
    submit, on that task's own release (a v3 case still at a step offers v3's source). 404 for
    any other form: a flow they may not start, a task they may only read or may not see, or a
    task whose form isn't `form_key`."""
    if task_id is not None:
        view = await tasks.open_task(ctx, user_id, task_id)
        if not view.editable or view.form_key != form_key:
            raise NotFound("No such field on this form")
        return view.release.workflow, view.form["schema"].get("properties", {})
    if not form_key.startswith("start:"):
        raise NotFound("No such field on this form")  # a task's form is asked with its task
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        release = await tasks._active(conn)
    try:
        tasks.startable_flow(release, form_key.removeprefix("start:"), me.groups)
    except Forbidden as e:
        raise NotFound("No such field on this form") from e
    form = release.forms.get(form_key)
    if form is None:
        raise NotFound("No such field on this form")
    return release.workflow, tasks.visible_form(form, me.levels)["schema"].get("properties", {})


async def search(
    ctx: ClientContext,
    user_id: UUID,
    form_key: str,
    field: str,
    q: str = "",
    cursor: str | None = None,
    task_id: str | None = None,
) -> Picks:
    """A page of what the field may pick (`q` searches its `show` columns; `cursor` is the last
    page's), on a form the user may fill (`_fillable`) that shows them the field."""
    workflow, props = await _fillable(ctx, user_id, form_key, task_id)
    if field not in props:
        raise NotFound("No such field on this form")
    src = source_of(workflow, field)
    if src is None:
        raise NotFound("This field picks from nothing")
    async with ctx.db.connect() as conn:
        after = _after(cursor)
        limit = OPTIONS if src.kind == "list" and _is_select(workflow, field) else PICK
        if src.kind == "list":
            rows = await list_rows(
                conn, src.key, q=q, after=after, limit=limit + 1, search=src.show
            )
            if limit == OPTIONS:  # a select's options: its label is its value
                items = [_option(r, src) for r in rows]
            else:
                items = [_found(r["id"], r["values"], src.show, r["label"].lower()) for r in rows]
        else:
            items = await flow_cases(conn, src, workflow, q=q, after=after, limit=limit + 1)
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
    """Which of `wanted` a list-backed select offers now: an active row's label column holds it.
    Asked of the database, so a list longer than the picker's `OPTIONS` checks every row (S3-56
    review)."""
    if not wanted or not src.show:
        return set()
    rows = await conn.execute(
        text(
            'select distinct "values" ->> :c as v from app.list_rows'
            ' where list_key = :k and active and "values" ->> :c = any(:w)'
        ),
        {"k": src.key, "c": src.show[0], "w": sorted(set(wanted))},
    )
    return set(rows.scalars())


async def with_options(
    conn: AsyncConnection, workflow: Mapping[str, Any], fields: Iterable[str]
) -> dict[str, Any]:
    """The workflow with, on each of `fields` that is a list-backed select, the options its list
    offers now: a sheet's values are matched to them as to a select's own (issue 744)."""
    known = dict(workflow.get("fields", {}))
    for key in set(fields):
        src = source_of(workflow, key)
        if src is None or not _is_select(workflow, key):
            continue
        rows = await conn.execute(
            text(
                'select distinct "values" ->> :c as v from app.list_rows'
                " where list_key = :k and active and \"values\" ->> :c <> ''"
            ),
            {"k": src.key, "c": src.show[0]},
        )
        known[key] = {
            **known[key],
            "options": [{"id": v, "label": v} for v in sorted(rows.scalars())],
        }
    return {**workflow, "fields": known}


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


async def current(
    ctx: ClientContext, user_id: UUID, field: str, id_: str, case_code: str
) -> Current:
    """The record a case picked, as it is now: its `show` columns, and whether the viewer may
    open it (a case). Only for a pick the case `case_code` holds, a case the viewer may see with
    the field not hidden from them (#56), read from the pick's own source by that case's release
    (S3-56 review): 404 otherwise, so codes can't be guessed through it."""
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        holder = (await tasks._cases_by_code(conn, [case_code])).get(case_code)
        if holder is None:
            raise NotFound("No such case")
        workflow = (await tasks._workflows(conn, [holder.release_version])).get(
            holder.release_version, {}
        )
        hidden = await tasks.hidden_now(conn, workflow, me.levels)
        held = (await _latest(conn, [holder.id]))[holder.id].get(field)
    from zm_api import cases  # cases imports tasks, which imports this module

    src = source_of(workflow, field)
    if (
        src is None
        or _is_select(workflow, field)
        or field in hidden
        or _ids(held, False) != [id_]
        or not await cases.visible(ctx, user_id, holder, me.levels)
    ):
        raise NotFound("No such pick")
    kind, _, key = str(held.get("source") or src.name).partition(":")
    if kind in ("list", "flow") and key:  # the source the pick came from, should a release move it
        src = Source(kind, key, src.show)  # type: ignore[arg-type]
    async with ctx.db.connect() as conn:
        if src.kind == "list":
            rows = await list_rows(conn, src.key, ids=[id_], limit=1, active=None)
            if not rows:
                return Current(columns={}, may_open=False)
            return Current(columns=_found(id_, rows[0]["values"], src.show).columns, may_open=False)
        case = (await tasks._cases_by_code(conn, [id_])).get(id_)
        if case is None or case.flow != src.key:
            return Current(columns={}, may_open=False)
        values = {**(await _latest(conn, [case.id]))[case.id], "code": case.code}
    may_open = await cases.visible(ctx, user_id, case, me.levels)
    return Current(columns=_found(id_, values, src.show).columns, may_open=may_open)


routes = client_router()


@routes.get("/lookups/{form_key}/{field}")
async def get_picks(
    form_key: str,
    field: str,
    ctx: ClientCtx,
    uid: UserId,
    q: str = "",
    cursor: str | None = None,
    task_id: str | None = None,
) -> Picks:
    """What a lookup (or a list-backed select) on the form may pick: its `show` columns only.
    A start form (`start:<flow>`) of a flow the user may start, or the form of the open task
    `task_id` they may submit; 404 for any other form, and for a field hidden from them."""
    return await search(ctx, uid, form_key, field, q[:100], cursor, task_id)


@routes.get("/lookups/{field}/current/{record_id}")
async def get_current(
    field: str, record_id: str, ctx: ClientCtx, uid: UserId, case: str
) -> Current:
    """A picked record as it is now, beside the snapshot of the case `case` (its code), which
    must hold this pick and be one the user may see."""
    return await current(ctx, uid, field, record_id, case)
