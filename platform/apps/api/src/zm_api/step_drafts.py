"""Saved answers of an open step (issue 478): one draft per engine task, whoever holds it.

`app.step_drafts` (client vault 0064) holds the form's values so far, who saved each field and when,
and the storage keys of its files. Taking, releasing, reassigning, asking a colleague and a hold
change who holds the engine's task, never the draft, so whoever holds the step next goes on from it
and may submit its files (`app.files.uploaded_by` stays who uploaded each).

- **Save** (`save`): only whoever holds the step. It sends the fields that changed (null clears
  one) with the version it read; when someone saved in between it is 409 `draft_changed`, and
  nothing is written. A field left out keeps what was saved, so someone the form hides a section
  from, or who fills only part of it, never blanks the rest. `saved` also holds the case's value
  the form was opened with (`seen`, issue 477): a save that lands after someone else's doesn't mean
  its writer saw theirs.
- **A colleague's answer** (`delegation`) goes into the draft too, so it outlives the question.
- **A submission cancelled** because the step was handed on (`handovers`, issue 506) leaves its
  answers here (`keep`), for the new holder to review and submit.
- **Who sees it** is the step's `draft_visible_to`: its holder (and whoever asked a colleague), also
  its supervisors (those who may reassign it), or also the group the step is offered to.
- **It ends** with the step: the submission's commit, or the storage cleanup once the engine has the
  task no more (`end_closed`). Until then the cleanup keeps its files.

Nothing in a draft is a case value: rules, KPIs, `show` and the case page read `app.case_values`,
which only a committed submission writes. An ended draft stays as a record; the table is keyed by
the engine's task and indexed by (case, step), so a step a repair cancelled before it was sent opens
with it when it comes again (`unsent`, issue 550).
"""

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import reassign, tasks
from zm_api.context import ClientContext
from zm_api.errors import (
    Conflict,
    FieldError,
    Forbidden,
    FormInvalid,
    NotFound,
    UnprocessableContent,
)
from zm_schema import forms as form_rules

_log = logging.getLogger("zm_api.step_drafts")

CHANGED = "Someone else saved this step's answers since you opened it. Sync to see them."
CHANGED_CODE = "draft_changed"
"""Tells this 409 from the others ("With <name>"): the form offers Sync."""
MAX_BYTES = 512 * 1024
"""A draft's values as JSON: far above any form, below what would hurt the vault."""


@dataclass(frozen=True)
class Row:
    version: int
    values: dict[str, Any]
    saved: dict[str, dict[str, Any]]
    files: list[str]
    updated_at: datetime
    updated_by: UUID


_COLUMNS = "version, values, saved, files, updated_at, updated_by, ended_at"


async def _read(conn: AsyncConnection, task_id: str, lock: str = "") -> Any:
    return (
        await conn.execute(
            text(f"select {_COLUMNS} from app.step_drafts where operaton_task_id = :t{lock}"),
            {"t": task_id},
        )
    ).first()


def _row(found: Any) -> Row:
    return Row(
        found.version,
        dict(found.values),
        dict(found.saved),
        list(found.files),
        found.updated_at,
        found.updated_by,
    )


async def unsent(
    conn: AsyncConnection, user_id: UUID, view: tasks.TaskView, after: datetime | None
) -> Any:
    """The answers saved but never sent (issue 478) on this step's earlier task, which a repair
    cancelled (issue 550): for whoever holds the step now, or saved them. Not inside a for-each:
    a draft doesn't say which item it was for."""
    if tasks.for_each_field(view.release.workflow, view.form_key) is not None:
        return None
    return (
        await conn.execute(
            text(
                "select values, updated_at from app.step_drafts where case_id = :c"
                " and task_def_key = :k and operaton_task_id <> :t"
                " and (updated_by = :u or :holds)"
                " and updated_at > coalesce(cast(:at as timestamptz), '-infinity')"
                " order by updated_at desc limit 1"
            ),
            {
                "c": view.case.id,
                "k": view.form_key,
                "t": view.task["id"],
                "u": user_id,
                "holds": view.task.get("assignee") == str(user_id),
                "at": after,
            },
        )
    ).first()


def _merged(
    before: Row | None,
    values: Mapping[str, Any],
    by: UUID,
    at: datetime,
    seen: Mapping[str, int] | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The draft's values and who saved each, with `values` over them: only a field whose value
    changed is `by`'s."""
    out = dict(before.values) if before else {}
    saved = dict(before.saved) if before else {}
    for field, value in values.items():
        if field in out and out[field] == value:
            continue
        # one cleared before any save is kept as null, so a value seeded into the form stays cleared
        out[field] = value
        saved[field] = {"by": str(by), "at": at.isoformat()}
        if seen is not None:  # null: the case had no value yet, or theirs was already out of date
            saved[field]["seen"] = seen.get(field)
    return out, saved


async def _write(
    conn: AsyncConnection,
    view: tasks.TaskView,
    user_id: UUID,
    before: Row | None,
    values: Mapping[str, Any],
    seen: Mapping[str, int] | None = None,
    *,
    capped: bool = True,
    typed: datetime | None = None,
) -> Row:
    """`values` over the draft read (and locked) as `before`, in the caller's transaction; the same
    row when nothing changed. `capped`: 422 when they are too long.
    `typed`: when they were given, if before now."""
    at = datetime.now(UTC)
    if seen is not None:  # a hidden field's is the one for all of them (`tasks.known`)
        told = {k: tasks.UNNAMED if k in view.hidden else k for k in values}
        seen = {k: seen[m] for k, m in told.items() if m in seen}
    merged, saved = _merged(before, values, user_id, typed or at, seen)
    if before is not None and merged == before.values:
        return before
    if capped and len(json.dumps(merged)) > MAX_BYTES:
        raise UnprocessableContent("These answers are too long to save")
    # by the whole form: a file in a section hidden from this user stays the draft's
    files = sorted(set(tasks._document_keys(view.release.forms[view.form_key], merged)))
    row = (
        await conn.execute(
            text(
                "insert into app.step_drafts (operaton_task_id, case_id, task_def_key, values,"
                " saved, files, updated_at, updated_by) values (:t, :c, :k, :v, :s, :f, :at, :by)"
                " on conflict (operaton_task_id) do nothing returning version"
                if before is None
                else "update app.step_drafts set version = version + 1, values = :v, saved = :s,"
                " files = :f, updated_at = :at, updated_by = :by"
                " where operaton_task_id = :t returning version"
            ).bindparams(bindparam("v", type_=JSONB), bindparam("s", type_=JSONB)),
            {
                "t": view.task["id"],
                "v": merged,
                "s": saved,
                "f": files,
                "at": at,
                "by": user_id,
                **(
                    {"c": view.case.id, "k": view.task["taskDefinitionKey"]}
                    if before is None
                    else {}
                ),
            },
        )
    ).first()
    if row is None:  # the first save of someone else landed between our read and our insert
        raise Conflict(CHANGED, code=CHANGED_CODE)
    return Row(row.version, merged, saved, files, at, user_id)


def _is_repeat(now: Row, user_id: UUID, values: Mapping[str, Any], version: int) -> bool:
    """Whether the draft's last save was this very one, whose answer never reached the sender: over
    the same version, by them, and of these fields and values alone. Then there is nothing to write
    and nobody else's answer to lose sight of."""
    last = {k for k, s in now.saved.items() if datetime.fromisoformat(s["at"]) == now.updated_at}
    return (
        now.version == version + 1
        and now.updated_by == user_id
        and last <= values.keys()
        and all(k in now.values and now.values[k] == v for k, v in values.items())
    )


async def save(
    ctx: ClientContext,
    user_id: UUID,
    task_id: str,
    values: Mapping[str, Any],
    version: int,
    seen: Mapping[str, int] | None = None,
) -> "Shown":
    """Save the changed fields of the step I hold over version `version` of its draft (0: none
    yet); the same save sent again, as its answer was lost, changes nothing. 409 when nobody holds
    it, someone else does, or the draft is at another version; 422 for
    a field the form doesn't have or a file that isn't this step's. The values aren't checked
    otherwise: a draft may be half an answer, and the submit checks everything."""
    view = await tasks.open_task(ctx, user_id, task_id)
    if view.task.get("assignee") is None:
        raise Conflict("Take this step first")
    tasks.refuse_if_with_another(view, user_id)
    if not view.editable:
        raise Forbidden(view.read_only_reason or "You can't fill this step")
    props = view.form["schema"].get("properties", {})
    errors = [FieldError(path=f"/{k}", message="Not a field of this form") for k in values]
    errors = [e for e in errors if e.path[1:] not in props]
    # the decision is made by submitting, and a computed field is the API's own
    kept = tasks.without_computed(view.release.forms[view.form_key], values)
    kept.pop(f"{view.form_key}_outcome", None)
    uploads = tasks._document_keys(view.form, kept)
    documents = await tasks.step_documents(ctx, view, user_id, uploads)
    for field in tasks.document_fields(view.form):
        mine = documents.get(field, [])
        if any(f not in mine for f in tasks._files(kept.get(field))):
            errors.append(FieldError(path=f"/{field}", message="Not a file uploaded to this field"))
    if errors:
        raise FormInvalid(errors)
    try:
        async with ctx.db.begin() as conn:
            await tasks._hold(conn, uploads)  # the storage cleanup can't take them meanwhile
            found = await _read(conn, task_id, " for update")
            if found is not None and found.ended_at is not None:
                raise Conflict("This step isn't open any more")
            if (asked := await _asked_for(conn, task_id, user_id)) is not None:
                kept = {k: v for k, v in kept.items() if k in (*asked, f"{view.form_key}_comment")}
            if (found.version if found is not None else 0) != version:
                if found is None or not _is_repeat(_row(found), user_id, kept, version):
                    raise Conflict(CHANGED, code=CHANGED_CODE)
            row = await _write(conn, view, user_id, _row(found) if found else None, kept, seen)
    except tasks.FileTaken:
        raise Conflict(tasks.FILE_GONE) from None
    return await _shown(ctx, user_id, view, row)


async def _asked_for(conn: AsyncConnection, task_id: str, user_id: UUID) -> list[str] | None:
    """The fields the user was asked to fill on this step (issue 554): the others are the owner's,
    and stay as they are. None: any."""
    return (
        await conn.execute(
            text(
                "select fields from app.task_delegations where operaton_task_id = :t"
                " and delegate = :me and resolved_at is null order by id desc limit 1"
            ),
            {"t": task_id, "me": user_id},
        )
    ).scalar_one_or_none()


async def saved_values(
    conn: AsyncConnection,
    view: tasks.TaskView,
    user_id: UUID,
    earlier: Mapping[str, Any],
) -> tuple[dict[str, Any], set[str]]:
    """The answers of the step's form so far: those saved, over the `earlier` ones it opened with
    (issue 474); and which the user saved."""
    found = await _read(conn, view.task["id"])
    if found is None or found.ended_at is not None:
        return dict(earlier), set()
    props = view.form["schema"].get("properties", {})
    mine = {k for k, s in found.saved.items() if s["by"] == str(user_id)}
    now = {**earlier, **found.values}
    return {k: v for k, v in now.items() if v is not None and k in props}, mine


async def refuse_if_changed(conn: AsyncConnection, task_id: str, version: int) -> None:
    """In the transaction that records a submission of a form opened on version `version` of the
    draft: 409 when newer answers were saved since, which it would replace unseen."""
    found = await _read(conn, task_id, " for update")
    if found is not None and found.ended_at is None and found.version != version:
        raise Conflict(CHANGED, code=CHANGED_CODE)


async def add_answer(
    conn: AsyncConnection,
    view: tasks.TaskView,
    user_id: UUID,
    values: Mapping[str, Any],
    seen: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """A colleague's checked answer, over the draft, in the transaction that stores it with their
    question. It may be part of the form (issue 554), so a field left out keeps what was saved:
    their form clears one by saving it empty. Returns the fields of the draft that are theirs."""
    found = await _read(conn, view.task["id"], " for update")
    if found is not None and found.ended_at is not None:
        return dict(values)
    before = _row(found) if found else None
    kept = tasks.without_computed(view.release.forms[view.form_key], values)
    if before is None and not kept:
        return {}
    row = await _write(conn, view, user_id, before, kept, seen)
    me = str(user_id)
    return {
        k: v
        for k, v in row.values.items()
        if v is not None and row.saved.get(k, {}).get("by") == me
    }


@dataclass(frozen=True)
class _Release:
    forms: Mapping[str, Any]


@dataclass(frozen=True)
class _Case:
    id: UUID


@dataclass(frozen=True)
class _Step:
    """What `_write` reads of a view."""

    case: _Case
    task: Mapping[str, Any]
    form_key: str
    release: _Release


async def keep(conn: AsyncConnection, sub: Any) -> None:
    """The answers of a submission that was cancelled as its step was handed on (issue 506), over
    the draft, in the caller's transaction: its row of `app.submissions`. Not the decision, which
    the new holder makes, nor a field a rule hid. What someone else saved since then stays."""
    form = (
        await conn.execute(
            text("select forms -> :k from app.releases where version = :v"),
            {"k": sub.form_key, "v": sub.release_version},
        )
    ).scalar_one()
    hidden = form_rules.hidden_fields(form["schema"], sub.values, sub.created_at)
    kept = {k: v for k, v in tasks.without_computed(form, sub.values).items() if k not in hidden}
    if sub.comment is not None:
        kept[f"{sub.form_key}_comment"] = sub.comment
    if not kept:
        return
    step = _Step(
        _Case(sub.case_id),
        {"id": sub.operaton_task_id, "taskDefinitionKey": sub.task_def_key},
        sub.form_key,
        _Release({sub.form_key: form}),
    )
    before = None
    for last in (False, True):  # again when someone's first save lands between the read and ours
        found = await _read(conn, sub.operaton_task_id, " for update")
        if found is not None:
            if found.ended_at is not None:
                return
            before = _row(found)
            for field, saved in before.saved.items():
                since = datetime.fromisoformat(saved["at"]) > sub.created_at
                if since and saved["by"] != str(sub.submitted_by):
                    kept.pop(field, None)
        try:
            # as old as the submission: not newer than what other steps saved since (issue 477)
            await _write(
                conn,
                step,  # type: ignore[arg-type]
                sub.submitted_by,
                before,
                kept,
                capped=False,
                typed=sub.created_at,
            )
            return
        except Conflict:
            if last:
                raise


# --- who sees it -------------------------------------------------------------------------------


def visible_to(view: tasks.TaskView) -> str:
    """The step's `draft_visible_to`; an approval step follows the task it approves."""
    flow = tasks._flow(view.release.workflow, view.case.flow)
    step = reassign.step_settings(flow, view.task["taskDefinitionKey"])
    return step.get("draft_visible_to") or "holder"


async def may_see(ctx: ClientContext, user_id: UUID, view: tasks.TaskView) -> bool:
    """Whether someone who can open the step (`tasks.open_task`) also sees its draft."""
    me = str(user_id)
    if view.task.get("assignee") == me or (
        view.task.get("owner") == me and reassign._asked(view.task)
    ):
        return True  # the holder, or the owner while a colleague helps
    audience = visible_to(view)
    if audience == "holder_and_supervisors":
        return await reassign.supervises(ctx, view)
    if audience == "step_group":
        links = await ctx.operaton.identity_links(view.task["id"])
        return any(k.get("groupId") in view.me.groups or k.get("userId") == me for k in links)
    return False


@dataclass(frozen=True)
class SavedField:
    by: UUID | None
    by_name: str | None
    at: datetime
    seen: int | None = None
    """What `tasks.known` said of the case's value as the form was opened, null without one
    (issue 477)."""
    knows: bool = False
    """Whether the save told `seen`; else only `at` says what may have been seen."""

    def saw(self, known: int, at: datetime) -> bool:
        """Whether whoever typed this answer had the case's value, `known` and saved `at`, on the
        form."""
        return self.seen == known if self.knows else at <= self.at


@dataclass(frozen=True)
class DraftFile:
    id: UUID
    field: str
    name: str
    uploaded_by_name: str | None


@dataclass(frozen=True)
class Shown:
    """A step's draft as one user sees it."""

    version: int
    visible: bool
    """False: answers are saved, but this user sees them only once they take the step."""
    values: dict[str, Any]
    saved_at: datetime | None = None
    saved_by_name: str | None = None
    fields: dict[str, SavedField] | None = None
    files: tuple[DraftFile, ...] = ()


async def for_view(ctx: ClientContext, user_id: UUID, view: tasks.TaskView) -> Shown | None:
    """The open step's draft for this user. None: nothing saved, or nothing they may know of; one
    they could open by taking the step only says so."""
    async with ctx.db.connect() as conn:
        found = await _read(conn, view.task["id"])
    if found is None or found.ended_at is not None:
        return None
    if not await may_see(ctx, user_id, view):
        if not view.editable or view.task.get("assignee") is not None:
            return None
        if any(s["by"] != str(user_id) for s in found.saved.values()):
            return Shown(found.version, False, {})
        # only their own answers: a submit of theirs that came back (issue 747)
    return await _shown(ctx, user_id, view, _row(found))


def _theirs(view: tasks.TaskView, row: Row, user_id: UUID, field: str) -> bool:
    """Whether the draft's `field` shows on this user's form. One a newer release hides from them is
    still on the form of whoever does the step: they get back what they typed there, never what
    someone else did."""
    if field not in view.form["schema"].get("properties", {}):
        return False
    return field not in view.hidden or row.saved.get(field, {}).get("by") == str(user_id)


async def _shown(ctx: ClientContext, user_id: UUID, view: tasks.TaskView, row: Row) -> Shown:
    from zm_api import holders  # it reads `reassign`, which reads this module

    key, workflow = view.task["taskDefinitionKey"], view.release.workflow
    flow = tasks._flow(workflow, view.case.flow)
    # whoever saved it has the step, or had it: told to whoever may reassign it
    unnamed = (
        flow is not None
        and holders.decided_by(workflow, flow, key, view.hidden)
        and not await reassign.supervises(ctx, view)
    )

    def known(who: UUID | str | None) -> bool:
        return not unnamed or str(who) == str(user_id)

    def theirs(field: str) -> bool:
        return _theirs(view, row, user_id, field)

    values = {k: v for k, v in row.values.items() if theirs(k)}
    saved = {k: s for k, s in row.saved.items() if theirs(k)}
    people = {UUID(s["by"]) for s in saved.values()} | {row.updated_by}
    defs = view.release.workflow.get("fields", {})
    if not view.editable:
        people |= tasks.person_ids(defs, values)
    async with ctx.db.connect() as conn:
        names = await tasks.names_of(conn, people)
        files = (
            (
                await conn.execute(
                    text(
                        "select f.id, f.field, f.name, f.uploaded_by, u.name as by_name"
                        " from app.files f"
                        " left join app.users u on u.id = f.uploaded_by"
                        " where f.key = any(:k) and f.version is null order by f.field, f.name"
                    ),
                    {"k": row.files},
                )
            ).all()
            if row.files
            else []
        )
    if not view.editable:  # read-only: each person by name, as `show` gives them
        values = tasks.named(defs, values, names)
    unknown = tasks.UNKNOWN_PERSON
    return Shown(
        version=row.version,
        visible=True,
        values=values,
        saved_at=row.updated_at,
        saved_by_name=names.get(str(row.updated_by), unknown) if known(row.updated_by) else None,
        fields={
            k: SavedField(
                UUID(s["by"]) if known(s["by"]) else None,
                names.get(s["by"], unknown) if known(s["by"]) else None,
                datetime.fromisoformat(s["at"]),
                s.get("seen"),
                "seen" in s,
            )
            for k, s in saved.items()
        },
        files=tuple(
            DraftFile(
                f.id,
                f.field,
                f.name,
                (f.by_name or unknown) if known(f.uploaded_by) else None,
            )
            for f in files
            if theirs(f.field)
        ),
    )


async def may_read_file(ctx: ClientContext, user_id: UUID, key: str) -> bool:
    """Whether the upload `key`, which nobody submitted yet, is in the draft of an open step this
    user sees."""
    async with ctx.db.connect() as conn:
        found = (
            await conn.execute(
                text(
                    "select operaton_task_id from app.step_drafts"
                    " where ended_at is null and :k = any(files)"
                ),
                {"k": key},
            )
        ).first()
    if found is None:
        return False
    try:
        view = await tasks.open_task(ctx, user_id, found.operaton_task_id)
    except NotFound:
        return False
    return await may_see(ctx, user_id, view)


# --- the end (run by the worker) ---------------------------------------------------------------


async def end_closed(ctx: ClientContext, page: int = 200) -> int:
    """End the drafts whose step the engine has no more (its case withdrawn, a lane cancelled, a
    timer): how many. A submitted step's ended with its commit, and one whose submission isn't
    settled waits for it. A case on hold keeps its tasks, so its drafts too."""
    async with ctx.db.connect() as conn:
        ids = list(
            (
                await conn.execute(
                    text(
                        "select d.operaton_task_id from app.step_drafts d where d.ended_at is null"
                        " and not exists (select 1 from app.submissions s where"
                        " s.operaton_task_id = d.operaton_task_id"
                        " and s.status in ('pending', 'completed')) order by d.operaton_task_id"
                    )
                )
            ).scalars()
        )
    gone: list[str] = []
    for at in range(0, len(ids), page):
        some = ids[at : at + page]
        still = {t["id"] for t in await ctx.operaton.all_tasks({"taskIdIn": some})}
        gone += [i for i in some if i not in still]
    if gone:
        async with ctx.db.begin() as conn:
            await conn.execute(
                text(
                    "update app.step_drafts set ended_at = now()"
                    " where operaton_task_id = any(:ids) and ended_at is null"
                ),
                {"ids": gone},
            )
    return len(gone)
