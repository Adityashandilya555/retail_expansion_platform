"""Comment threads on a case and on its tasks (#250, S3-52).

Stored in `app.comments` (migration 0024), never as Operaton comments: bodies, mentions and files
stay with us (D5). A case comment has no task; a task comment carries the Operaton task id and its
definition key, and the task must belong to the case.

- Who sees them: whoever may see the case (`cases.visible`, the case scope of #56) sees all of its
  comments, case and task ones; anyone else gets 404, like the case itself.
- Who writes: the same people. A mention names an active user who can see the case, else 422 at
  `mentions.<i>`; files are the author's confirmed uploads for a comment on this case, from
  `POST /app/files/upload` with `case` (the comment slot, `files.comment_slot`). No other upload
  attaches: one made for a form is that form's (issue 676).
- Edit: the author, within 15 minutes (`edited_at` is set), else 409. Nothing is deleted.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import text

from zm_api import cases, notifications, releases, scope, tasks
from zm_api.context import ClientContext
from zm_api.errors import (
    Conflict,
    FieldError,
    Forbidden,
    FormInvalid,
    NotFound,
)

EDIT_WINDOW = timedelta(minutes=15)
MAX_LISTED = 20
MAX_PEOPLE = 200

Body = Annotated[str, StringConstraints(min_length=1, max_length=5000)]


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class PersonRef(_Model):
    id: UUID
    name: str


class FileRef(_Model):
    id: UUID
    name: str


class CommentIn(_Model):
    body: Body
    task_id: str | None = None
    """An open task of the case: the comment belongs to it. Absent: a comment on the case."""
    mentions: list[UUID] = Field(default=[], max_length=MAX_LISTED)
    """People who can see the case (at most 20); each gets a notice that opens the comment."""
    file_ids: list[UUID] = Field(default=[], max_length=MAX_LISTED)
    """Confirmed uploads of yours for a comment on this case (`POST /app/files/upload` with
    `case`; at most 20), attached to the comment."""


class CommentEdit(_Model):
    body: Body


class CommentOut(_Model):
    id: int
    task_id: str | None
    task_def_key: str | None
    author: UUID
    author_name: str
    body: str
    mentions: list[PersonRef]
    files: list[FileRef]
    at: datetime
    edited_at: datetime | None


@dataclass(frozen=True)
class Row:
    id: int
    case_id: UUID
    operaton_task_id: str | None
    task_def_key: str | None
    author: UUID
    body: str
    mentions: list[UUID]
    file_ids: list[UUID]
    at: datetime
    edited_at: datetime | None


_COLUMNS = (
    "id, case_id, operaton_task_id, task_def_key, author, body, mentions, file_ids, at, edited_at"
)


# --- reads of the world around a comment -----------------------------------------------------


async def _open_case(
    ctx: ClientContext, user_id: UUID, code: str, *, write: bool = False
) -> tuple[tasks.Person, tasks.Case]:
    """The case, for someone who may see it; 404 for any other (and for another client's code).
    `write`: 409 while it is archived."""
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        case = (await tasks._cases_by_code(conn, [code])).get(code)
    if case is None or not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    if write:
        tasks.refuse_archived(case)
    return me, case


async def _task_def_key(ctx: ClientContext, case: tasks.Case, task_id: str) -> str:
    """The definition key of an open task of `case`; 404 for any other task."""
    task = await ctx.operaton.get_task(task_id)
    found = await tasks._items(ctx, [task], None)
    if not found or found[0][1].id != case.id:
        raise NotFound("No such task")
    return str(task["taskDefinitionKey"])


async def _people(ctx: ClientContext, ids: list[UUID]) -> dict[UUID, tuple[str, bool]]:
    """id → (name, active) of each of `ids` the client has."""
    if not ids:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select id, name, status from app.users where id = any(:ids)"), {"ids": ids}
        )
        return {r.id: (r.name, r.status == "active") for r in rows}


@dataclass(frozen=True)
class Member:
    name: str
    levels: dict[str, int]
    roles: frozenset[str]
    admin: bool
    regions: dict[str, str] = dc_field(default_factory=dict)
    """Department → region (issue 256, opt-in)."""
    holdings: scope.Holdings = dc_field(default_factory=dict)
    """Role → the regions they hold it for (#510)."""


@dataclass(frozen=True)
class Directory:
    """The client's active people and who took part in the case, from three small queries."""

    people: dict[UUID, Member]
    involved: frozenset[UUID]
    """Who started the case or committed a step in it."""
    workflow: Mapping[str, Any] | None


async def _directory(ctx: ClientContext, case: tasks.Case) -> Directory:
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select u.id, u.name, u.is_client_admin, m.department, m.level, m.region"
                " from app.users u"
                " left join app.memberships m on m.user_id = u.id where u.status = 'active'"
                " order by u.name, u.email"
            )
        )
        found: dict[UUID, tuple[str, bool, dict[str, int], dict[str, str]]] = {}
        for r in rows:
            _, _, levels, regions = found.setdefault(
                r.id, (r.name, bool(r.is_client_admin), {}, {})
            )
            if r.department is not None:
                levels[r.department] = r.level
                if r.region:
                    regions[r.department] = r.region
        held: dict[UUID, list[tuple[str, str | None]]] = {}
        # with those of whoever they cover today, as `scope.holdings`
        by_role = await conn.execute(
            text(
                "select user_id, role, region from app.role_holders union all"
                " select a.cover, h.role, h.region from app.role_holders h join app.away a"
                " on a.user_id = h.user_id and current_date between a.starts_on and a.ends_on"
                " join app.users p on p.id = a.user_id and p.status = 'active'"
            )
        )
        for r in by_role:
            held.setdefault(r.user_id, []).append((r.role, r.region))
        roles = {i: scope.holdings_of(rows) for i, rows in held.items()}
        took_part = await conn.execute(
            text(
                "select created_by as u from app.cases where id = :c union select submitted_by"
                " from app.submissions where case_id = :c and status = 'committed'"
            ),
            {"c": case.id},
        )
        involved = frozenset(r.u for r in took_part)
        release = await releases.active_release(conn)
    people = {
        i: Member(name, levels, frozenset(roles.get(i, {})), admin, regions, roles.get(i, {}))
        for i, (name, admin, levels, regions) in found.items()
    }
    return Directory(people, involved, release.workflow if release else None)


async def _task_people(ctx: ClientContext, case: tasks.Case) -> tuple[set[str], set[str]]:
    """The user ids and group ids the case's open tasks name (holder, owner, candidates): one
    task query and one identity-links call per open task."""
    users: set[str] = set()
    groups: set[str] = set()
    for t in await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code}):
        users |= {u for u in (t.get("assignee"), t.get("owner")) if u}
        for link in await ctx.operaton.identity_links(t["id"]):
            if link.get("userId"):
                users.add(link["userId"])
            if link.get("groupId"):
                groups.add(link["groupId"])
    return users, groups


async def _mentionable_ids(ctx: ClientContext, case: tasks.Case) -> dict[UUID, str]:
    """Every active person who can see `case` (id → name), computed once for everyone instead of
    asking `cases.visible` per person (each a few engine calls): those whose scope is `all`; those
    whose `department` scope has reached the case (one `_reached` per department); and those who
    took part (started it, committed a step, hold or may take an open task of it). The same rule
    as `cases.visible`, read from the case's side."""
    directory = await _directory(ctx, case)
    workflow = directory.workflow
    scopes = {
        i: (
            scope.scope_of(workflow, m.levels, m.admin, m.holdings),
            scope.level_scopes(workflow or {}, m.levels),
        )
        for i, m in directory.people.items()
    }
    # a held role that sees a region or a condition (#510): read off the case's latest values
    people = directory.people.values()
    reads = set().union(*(scope.role_reads(workflow, m.holdings) for m in people))
    values = await _latest(ctx, case, reads) if reads else {}
    wide = {
        d
        for _, per in scopes.values()
        for d, sc in per.items()
        if scope.WIDTH[sc] >= scope.WIDTH["department"]
    }
    reached: set[str] = set()
    if any(sc == "department" for sc, _ in scopes.values()):
        for d in sorted(wide):
            if case.code in await cases._reached(ctx, frozenset({d}), [case]):
                reached.add(d)
    users, groups = await _task_people(ctx, case)
    out: dict[UUID, str] = {}
    for i, m in directory.people.items():
        sc, per = scopes[i]
        held = tasks.Person(i, m.levels, m.roles, m.regions).groups & groups
        if (
            sc == "all"
            or i in directory.involved
            or scope.role_admits(workflow, m.holdings, values)
            or str(i) in users
            or held
            or (
                sc == "department"
                and any(
                    d in reached and scope.WIDTH[x] >= scope.WIDTH["department"]
                    for d, x in per.items()
                )
            )
        ):
            out[i] = m.name
    return out


async def _latest(ctx: ClientContext, case: tasks.Case, fields: set[str]) -> dict[str, Any]:
    """The case's latest value of each of `fields`."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select distinct on (field) field, value from app.case_values"
                " where case_id = :c and field = any(:f) order by field, at desc, id desc"
            ),
            {"c": case.id, "f": sorted(fields)},
        )
        return {r.field: r.value for r in rows}


async def _files(ctx: ClientContext, ids: list[UUID]) -> dict[UUID, str]:
    if not ids:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select id, name from app.files where id = any(:ids)"), {"ids": ids}
        )
        return {r.id: r.name for r in rows}


# --- rows ------------------------------------------------------------------------------------


NOT_FOR_COMMENT = "Attach this file again: it wasn't uploaded for a comment on this case"


async def _insert(
    ctx: ClientContext,
    case: tasks.Case,
    author: UUID,
    body: str,
    task: tuple[str, str] | None,
    mentions: list[UUID],
    file_ids: list[UUID],
) -> Row:
    """The row, with its files held from the storage cleanup in the same transaction."""
    from zm_api.files import COMMENT  # files imports this module the same way

    async with ctx.db.begin() as conn:
        if file_ids:
            rows = await conn.execute(
                text(
                    "select id, key from app.files where id = any(:ids)"
                    " and uploaded_by = :u and status = 'confirmed'"
                    " and case_id = :c and task_def_key = :k and field = :k and version is null"
                ),
                {"ids": file_ids, "u": author, "c": case.id, "k": COMMENT},
            )
            keys = {r.id: r.key for r in rows}
            lost = [i for i, f in enumerate(file_ids) if f not in keys]
            if lost:
                raise FormInvalid(
                    [FieldError(path=f"file_ids.{i}", message=NOT_FOR_COMMENT) for i in lost]
                )
            try:
                await tasks._hold(conn, list(keys.values()))
            except tasks.FileTaken as e:
                raise Conflict("An upload went away: attach it again") from e
        await tasks.hold_unarchived(conn, case.id)  # it may have been archived since it was read
        found = (
            await conn.execute(
                text(
                    "insert into app.comments (case_id, operaton_task_id, task_def_key, author,"
                    " body, mentions, file_ids) values (:c, :t, :k, :a, :b, :m, :f)"
                    f" returning {_COLUMNS}"
                ),
                {
                    "c": case.id,
                    "t": task[0] if task else None,
                    "k": task[1] if task else None,
                    "a": author,
                    "b": body,
                    "m": mentions,
                    "f": file_ids,
                },
            )
        ).one()
        row = Row(*found)
        for who in dict.fromkeys(mentions):  # #231: one event per mentioned user
            await notifications.emit(
                conn,
                "mentioned",
                case.id,
                f"mentioned:{row.id}:{who}",
                task_id=task[0] if task else None,
                task_key=task[1] if task else None,
                actor=author,
                payload={"user": str(who), "comment": row.id},
            )
    return row


async def _rows(ctx: ClientContext, case_id: UUID, task_id: str | None) -> list[Row]:
    where = "case_id = :c" + (" and operaton_task_id = :t" if task_id is not None else "")
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(f"select {_COLUMNS} from app.comments where {where} order by at, id"),
            {"c": case_id, "t": task_id},
        )
        return [Row(*r) for r in rows]


async def _get(ctx: ClientContext, case_id: UUID, comment_id: int) -> Row | None:
    async with ctx.db.connect() as conn:
        found = (
            await conn.execute(
                text(f"select {_COLUMNS} from app.comments where id = :i and case_id = :c"),
                {"i": comment_id, "c": case_id},
            )
        ).one_or_none()
    return Row(*found) if found else None


async def _edit(
    ctx: ClientContext, case_id: UUID, comment_id: int, author: UUID, body: str
) -> Row | None:
    """The row, edited, or None when it isn't this author's, is another case's or is past the
    window: the one statement checks all three."""
    async with ctx.db.begin() as conn:
        await tasks.hold_unarchived(conn, case_id)
        found = (
            await conn.execute(
                text(
                    "update app.comments set body = :b, edited_at = now() where id = :i"
                    " and case_id = :c and author = :u and at > now() - interval '15 minutes'"
                    f" returning {_COLUMNS}"
                ),
                {"b": body, "i": comment_id, "c": case_id, "u": author},
            )
        ).one_or_none()
    return Row(*found) if found else None


async def _render(ctx: ClientContext, rows: list[Row]) -> list[CommentOut]:
    people = await _people(ctx, sorted({p for r in rows for p in [r.author, *r.mentions]}))
    files = await _files(ctx, sorted({f for r in rows for f in r.file_ids}))
    return _named(rows, people, files)


def _named(
    rows: list[Row], people: Mapping[UUID, tuple[str, bool]], files: Mapping[UUID, str]
) -> list[CommentOut]:
    unknown = tasks.UNKNOWN_PERSON

    def ref(i: UUID) -> PersonRef:
        return PersonRef(id=i, name=people.get(i, (unknown, False))[0])

    return [
        CommentOut(
            id=r.id,
            task_id=r.operaton_task_id,
            task_def_key=r.task_def_key,
            author=r.author,
            author_name=ref(r.author).name,
            body=r.body,
            mentions=[ref(m) for m in r.mentions],
            files=[FileRef(id=f, name=files[f]) for f in r.file_ids if f in files],
            at=r.at,
            edited_at=r.edited_at,
        )
        for r in rows
    ]


# --- the operations --------------------------------------------------------------------------


async def list_comments(
    ctx: ClientContext, user_id: UUID, code: str, task_id: str | None = None
) -> list[CommentOut]:
    """The case's comments, oldest first (with `task_id`, that task's only); 404 out of scope."""
    _, case = await _open_case(ctx, user_id, code)
    return await _render(ctx, await _rows(ctx, case.id, task_id))


async def post(ctx: ClientContext, user_id: UUID, code: str, body: CommentIn) -> CommentOut:
    """Add a comment: 404 out of the case's scope or for a task of another case, 422 for a
    mention of someone who can't see the case or a file that isn't the author's."""
    _, case = await _open_case(ctx, user_id, code, write=True)
    task = None
    if body.task_id is not None:
        task = (body.task_id, await _task_def_key(ctx, case, body.task_id))
    mentions = list(dict.fromkeys(body.mentions))
    file_ids = list(dict.fromkeys(body.file_ids))
    # what the answer shows, read before the comment is saved: a full pool after that would say
    # "try again" about one that is there, and it would be posted twice (#749)
    known, files = await _people(ctx, sorted({user_id, *mentions})), await _files(ctx, file_ids)
    errors = []
    if mentions:
        can = await _mentionable_ids(ctx, case)  # once, however many are named
        for i, who in enumerate(body.mentions):
            if who in can:
                continue
            name = known.get(who)
            message = "No such person" if name is None else f"{name[0]} can't see this case"
            errors.append(FieldError(path=f"mentions.{i}", message=message))
    if errors:
        raise FormInvalid(errors)
    row = await _insert(ctx, case, user_id, body.body, task, mentions, file_ids)
    return _named([row], known, files)[0]


async def edit(
    ctx: ClientContext, user_id: UUID, code: str, comment_id: int, body: str
) -> CommentOut:
    """Change a comment's body: its author only (403), within 15 minutes (409). One UPDATE
    decides; only when it changed nothing does a read tell the two refusals apart."""
    _, case = await _open_case(ctx, user_id, code, write=True)
    row = await _edit(ctx, case.id, comment_id, user_id, body)
    if row is None:
        found = await _get(ctx, case.id, comment_id)
        if found is None:
            raise NotFound("No such comment")
        if found.author != user_id:
            raise Forbidden("Only the author can edit a comment")
        raise Conflict("Comments can't be edited after 15 minutes")
    return (await _render(ctx, [row]))[0]


async def mentionable(
    ctx: ClientContext, user_id: UUID, code: str, q: str | None = None
) -> list[PersonRef]:
    """The active people who can see the case (so may be mentioned), by name, at most 200; `q`
    keeps those whose name contains it (any case). 404 out of scope."""
    _, case = await _open_case(ctx, user_id, code)
    found = sorted((n, i) for i, n in (await _mentionable_ids(ctx, case)).items())
    needle = (q or "").strip().casefold()
    return [PersonRef(id=i, name=n) for n, i in found if needle in n.casefold()][:MAX_PEOPLE]
