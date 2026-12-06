"""Comment threads on a case and on its tasks (#250, S3-52).

Stored in `app.comments` (migration 0023), never as Operaton comments: bodies, mentions and files
stay with us (D5). A case comment has no task; a task comment carries the Operaton task id and its
definition key, and the task must belong to the case.

- Who sees them: whoever may see the case (`cases.visible`, the case scope of #56) sees all of its
  comments, case and task ones; anyone else gets 404, like the case itself.
- Who writes: the same people. A mention names an active user who can see the case, else 422 at
  `mentions.<i>`; files are the author's confirmed uploads, from `POST /app/files/upload` with
  `case` (the comment slot, `files.comment_slot`) or a start form's, claimed for the case the way a
  start claims its uploads (`tasks._hold`, `tasks._claim`).
- Edit: the author, within 15 minutes (`edited_at` is set), else 409. Nothing is deleted.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text

from zm_api import cases, tasks
from zm_api.context import ClientContext
from zm_api.errors import (
    Conflict,
    FieldError,
    Forbidden,
    FormInvalid,
    NotFound,
    Unauthorized,
)

EDIT_WINDOW = timedelta(minutes=15)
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
    mentions: list[UUID] = []
    """People who can see the case; they are told once notifications exist."""
    file_ids: list[UUID] = []
    """Confirmed uploads of yours, attached to the comment."""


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
    ctx: ClientContext, user_id: UUID, code: str
) -> tuple[tasks.Person, tasks.Case]:
    """The case, for someone who may see it; 404 for any other (and for another client's code)."""
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        case = (await tasks._cases_by_code(conn, [code])).get(code)
    if case is None or not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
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


async def _sees(ctx: ClientContext, user_id: UUID, case: tasks.Case) -> bool:
    """Whether the user is in the case's scope; a deactivated one is not."""
    try:
        async with ctx.db.connect() as conn:
            them = await tasks.person(conn, user_id)
    except Unauthorized:
        return False
    return await cases.visible(ctx, user_id, case, them.levels)


async def _files(ctx: ClientContext, ids: list[UUID]) -> dict[UUID, str]:
    if not ids:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select id, name from app.files where id = any(:ids)"), {"ids": ids}
        )
        return {r.id: r.name for r in rows}


# --- rows ------------------------------------------------------------------------------------


async def _insert(
    ctx: ClientContext,
    case: tasks.Case,
    author: UUID,
    body: str,
    task: tuple[str, str] | None,
    mentions: list[UUID],
    file_ids: list[UUID],
) -> Row:
    """The row, with the files claimed for the case in the same transaction."""
    async with ctx.db.begin() as conn:
        if file_ids:
            rows = await conn.execute(
                text(
                    "select id, key, case_id from app.files where id = any(:ids)"
                    " and uploaded_by = :u and status = 'confirmed'"
                    " and (case_id is null or (case_id = :c and task_def_key = 'comment'))"
                ),
                {"ids": file_ids, "u": author, "c": case.id},
            )
            found_files = list(rows)
            keys = {r.id: r.key for r in found_files}
            loose = [r.key for r in found_files if r.case_id is None]
            lost = [i for i, f in enumerate(file_ids) if f not in keys]
            if lost:
                raise FormInvalid(
                    [
                        FieldError(path=f"file_ids.{i}", message="Not an upload of yours")
                        for i in lost
                    ]
                )
            try:
                await tasks._hold(conn, list(keys.values()))
                await tasks._claim(conn, case.id, loose, author)  # start uploads change hands
            except tasks.FileTaken as e:
                raise Conflict("An upload went away: attach it again") from e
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
    return Row(*found)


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


async def _update(ctx: ClientContext, comment_id: int, body: str, at: datetime) -> Row:
    async with ctx.db.begin() as conn:
        found = (
            await conn.execute(
                text(
                    "update app.comments set body = :b, edited_at = :at where id = :i"
                    f" returning {_COLUMNS}"
                ),
                {"b": body, "at": at, "i": comment_id},
            )
        ).one()
    return Row(*found)


async def _render(ctx: ClientContext, rows: list[Row]) -> list[CommentOut]:
    people = await _people(ctx, sorted({p for r in rows for p in [r.author, *r.mentions]}))
    files = await _files(ctx, sorted({f for r in rows for f in r.file_ids}))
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
    _, case = await _open_case(ctx, user_id, code)
    task = None
    if body.task_id is not None:
        task = (body.task_id, await _task_def_key(ctx, case, body.task_id))
    mentions = list(dict.fromkeys(body.mentions))
    people = await _people(ctx, mentions)
    errors = []
    for i, who in enumerate(body.mentions):
        known = people.get(who)
        if known is None:
            errors.append(FieldError(path=f"mentions.{i}", message="No such person"))
        elif not known[1] or not await _sees(ctx, who, case):
            errors.append(
                FieldError(path=f"mentions.{i}", message=f"{known[0]} can't see this case")
            )
    if errors:
        raise FormInvalid(errors)
    # #231: notify mentions
    row = await _insert(
        ctx, case, user_id, body.body, task, mentions, list(dict.fromkeys(body.file_ids))
    )
    return (await _render(ctx, [row]))[0]


async def edit(
    ctx: ClientContext, user_id: UUID, code: str, comment_id: int, body: str
) -> CommentOut:
    """Change a comment's body: its author only (403), within 15 minutes (409)."""
    _, case = await _open_case(ctx, user_id, code)
    row = await _get(ctx, case.id, comment_id)
    if row is None:
        raise NotFound("No such comment")
    if row.author != user_id:
        raise Forbidden("Only the author can edit a comment")
    now = datetime.now(UTC)
    if now - row.at > EDIT_WINDOW:
        raise Conflict("Comments can't be edited after 15 minutes")
    return (await _render(ctx, [await _update(ctx, comment_id, body, now)]))[0]


async def mentionable(ctx: ClientContext, user_id: UUID, code: str) -> list[PersonRef]:
    """The active people who can see the case (so may be mentioned), by name; 404 out of scope."""
    _, case = await _open_case(ctx, user_id, code)
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select id, name from app.users where status = 'active' order by name, email")
        )
        everyone = [PersonRef(id=r.id, name=r.name) for r in rows]
    return [p for p in everyone if await _sees(ctx, p.id, case)]
