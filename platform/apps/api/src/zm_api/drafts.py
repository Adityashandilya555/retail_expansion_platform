"""A client's draft and its change log (#33, S2-03): every edit is a logged JSON patch with undo.

`apply_change` is how a draft is edited (the agent's tools, #36, and the theme picker): it applies
an RFC 6902 patch to a copy, validates the result with `zm_schema.validate` (S1-07, including the
`schema_version` check of D14), and writes the draft and its `app.draft_changes` row in one
transaction holding the draft's row lock, so changes apply one at a time. A change that doesn't
apply, or brings in problems the draft didn't have, writes nothing and comes back as a 422 listing
them (problems it already had don't block it). A caller that passes the sha256 of the draft it
read gets a 409 when the draft has changed since. A change is also checked against every
published release's fields (S2-25, `zm_api.versioning`): a type change or a deleted field is a
problem like any other, and `/validate` and publish report it too. So is a required field that a
form places and the client app can't fill (#172, `fill_errors`).

`undo` takes one change back, the one named or the newest not yet undone (of a conversation, when
there is one), and keeps every change made after it (issue 534). It is a new row pointing at the
change (`undoes`), so the log only grows: 0005's trigger refuses updates and deletes, and zm_api
has no grant for them. Each row keeps the sha256 of the draft it left. Undo refuses (409) when the
log doesn't lead from the draft back to the change, i.e. something wrote it outside the log since
(`zm-api seed-draft`, SQL), and when a later change touched the same part or builds on it. With
nothing after it, it restores the exact earlier state without validating it again, so a state
today's rules reject stays reachable; `/validate` and publish report it. Past later changes, the
result is validated. Either way it may not delete or retype a published field, or take away a
department or level people are in. `diff_vs_live` compares the draft with the active release.
`/live` is that release's document.
Owners reach all of it under `/owner/clients/{id}/draft`.
"""

import asyncio
import copy
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, get_args
from uuid import UUID

import jsonpatch
import jsonpointer
from fastapi import Depends, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import draft_diff, rebase, releases, versioning
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.errors import Conflict, FieldError, NotFound, UnprocessableContent
from zm_api.registry import get_client
from zm_schema import (
    Error,
    SchemaVersionError,
    WorkflowV1,
    coverage,
    flat_stage_models,
    semantics,
    validate,
)
from zm_schema.at_once import shared_fields
from zm_schema.errors import join
from zm_schema.missing import MAY_BE_EMPTY, missing_values
from zm_schema.models import Backdrop, Decision, FieldType, ForEachBlock, Parallel, RuleStep
from zm_schema.reach import tight_targets
from zm_schema.semantics import (
    Place,
    limit_warnings,
    must_be_warnings,
    page_warnings,
    priority_warnings,
    stage_items,
    stage_tasks,
    start_rule_warnings,
    table_warnings,
    watch_warnings,
)
from zm_schema.versioning import upgrade

Patch = list[dict[str, Any]]
NO_DRAFT = "This client has no draft yet"

# The field types @zm/forms draws as an input (`Field` in packages/zm-forms/src/ZmForm.tsx): every
# type since S3-55 but `info`, which the form shows as guidance text with no value. A test keeps
# the two in step.
V1_RENDERS = frozenset(get_args(FieldType)) - {"info"}
# What a person can fill in the client app: a required field of any other type would stop every
# case at the form that places it (`fill_errors`). `info` holds no value, so it never stops one.
FILLABLE = V1_RENDERS | {"info"}


class ChangeOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: int
    at: datetime
    author_owner_id: UUID
    conversation_id: UUID | None
    change_request_id: UUID | None
    tool: str
    """What made the change: an agent tool's name, `set_theme` or `undo`."""
    patch: Patch
    """The RFC 6902 operations applied to the draft."""
    summary: str
    undoes: int | None
    """On an undo's row, the change it undid."""
    after_sha256: str
    """The sha256 of the draft it left, over jsonb's text form."""


class DraftOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    workflow: dict[str, Any]
    template_key: str | None
    base_version: int | None
    """The release this draft was published as; null until publish records it."""
    updated_at: datetime
    updated_by: UUID | None
    reopened: list[str] = []
    """What an undo sent back to review: the approved change requests, in one line each, that have
    no edit left in the draft (issue 700)."""


class KeyChanges(BaseModel):
    added: list[str]
    removed: list[str]
    changed: list[str]


class ValueChange(BaseModel):
    live: str | None
    draft: str | None


class LiveOut(BaseModel):
    version: int
    workflow: dict[str, Any]


class DraftDiff(BaseModel):
    """What publishing the draft would change; `groups` empty = nothing."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    groups: list[draft_diff.DiffGroup]
    """Every change in plain words, by people and access, flow, forms, deadlines and pages; a
    group without a change is left out. The rest names the keys of some parts, for a reader that
    works by key."""

    stages: KeyChanges
    """By `<flow>.<stage>`: its name, department, `after`, the order of its tasks and its rule
    steps."""
    tasks: KeyChanges
    """By task id, across every flow; moving a task to another stage changes it."""
    fields: KeyChanges
    """By field key."""
    rules: KeyChanges
    """By rule table key (issue 228)."""
    brief: KeyChanges
    """By brief item id (issue 352): what the agent asked, and the answers."""
    blocks: list[str]
    """Keys of pages whose blocks changed, added and removed pages included."""
    theme: ValueChange | None
    """Null when unchanged."""
    accent: ValueChange | None
    """Null when unchanged."""


# --- patches and diffs (no database) ---------------------------------------------------------


def _canonical(doc: Any) -> str:
    return json.dumps(doc, sort_keys=True)


def _errors(errors: list[Error]) -> list[FieldError]:
    """Paths are `workflow.json` paths, e.g. `flows[0].stages[1].after[0]`."""
    return [FieldError(path=e.path, message=e.message) for e in errors]


def inverse(before: dict[str, Any], after: dict[str, Any]) -> Patch:
    """The patch that turns `after` back into `before`. jsonpatch's diff can get list moves
    wrong, so one that doesn't give back `before` exactly becomes a whole-document replace."""
    patch = jsonpatch.make_patch(after, before).patch
    with suppress(jsonpatch.JsonPatchException, jsonpointer.JsonPointerException):
        if _canonical(jsonpatch.apply_patch(after, patch)) == _canonical(before):
            return patch
    return [{"op": "replace", "path": "", "value": before}]


def _invalid(errors: list[Error]) -> UnprocessableContent:
    return UnprocessableContent("The change would make the draft invalid", errors=_errors(errors))


def _apply(doc: dict[str, Any], patch: Patch) -> dict[str, Any]:
    """`doc` with `patch` applied; both are left alone (jsonpatch puts the patch's own values in
    the result, so a later operation inside one would change the patch, as logged). A patch that
    doesn't apply is a 422, malformed ones too (jsonpatch raises TypeError for e.g. `"from": 3`)."""
    try:
        return jsonpatch.apply_patch(doc, copy.deepcopy(patch))
    except (jsonpatch.JsonPatchException, jsonpointer.JsonPointerException, TypeError) as e:
        raise _invalid([Error("$", f"the patch doesn't apply: {e}")]) from None


def fill_errors(doc: Any, published: Sequence[dict[str, Any]] = ()) -> list[Error]:
    """Each place a form that cases reach (a flow's start form or a task's) puts a required field
    the client app can't fill (#172): it would stop every case at that form, so it is a problem.
    As in a compiled form (`zm_compiler.forms.build_form`), a hidden, `info` or `computed` field
    is never asked for, and a field placed twice counts once. A field in a published release
    (`published`, every release's fields) can't change type (S2-25), so for it the fix is only to
    make it optional. A broken draft has none: validate says why."""
    if not isinstance(doc, dict):
        return []
    try:
        wf = WorkflowV1.model_validate(upgrade(dict(doc)), context={"structural_only": True})
    except ValueError:  # ValidationError and SchemaVersionError are ValueErrors
        return []
    reached = {flow.start.form for flow in wf.flows} | {
        key
        for flow in wf.flows
        for stage in flat_stage_models(wf, flow)
        for t, _, _ in stage_tasks(stage, "")
        for key in t.forms
    }
    passes = FILLABLE | {"info", "computed"}
    released = {key for fields in published for key in fields}
    found = []
    for name, form in wf.forms.items():
        if name not in reached:
            continue
        seen: set[str] = set()
        for i, section in enumerate(form.sections):
            for j, row in enumerate(section.rows):
                for k, cell in enumerate(row):
                    f = wf.fields.get(cell.field)
                    if f is None or f.hidden or cell.field in seen:
                        continue
                    seen.add(cell.field)
                    if f.required and f.type not in passes:
                        where = join("forms", name, "sections", i, "rows", j, k, "field")
                        why = f"'{cell.field}' (type: {f.type}) can't be filled in the app yet"
                        fix = "" if cell.field in released else " or pick another type"
                        found.append(Error(where, f"{why}: make it optional{fix}"))
    return found


def problems(doc: Any, published: Sequence[dict[str, Any]]) -> list[Error]:
    """The draft's schema problems, the required fields the app can't fill, then what it does to
    the published fields (S2-25). A draft that isn't an object has only the first. An empty flow or
    stage isn't one: a draft may hold it (`empty_errors`)."""
    errors = validate(doc, draft=True)
    if not isinstance(doc, dict):  # "a workflow document must be a JSON object"
        return errors
    return errors + fill_errors(doc, published) + versioning.errors(published, doc)


def empty_errors(doc: Any) -> list[Error]:
    """Issue 536: the flows with no stage and stages with no step, which a change may leave in a
    draft but Publish, preview and the sandbox refuse. A broken draft has none: validate says
    why."""
    if not isinstance(doc, dict):
        return []
    try:
        wf = WorkflowV1.model_validate(upgrade(dict(doc)), context={"structural_only": True})
    except ValueError:  # ValidationError and SchemaVersionError are ValueErrors
        return []
    return semantics.empty_errors(wf)


def patched(
    doc: dict[str, Any], patch: Patch, published: Sequence[dict[str, Any]] = ()
) -> tuple[dict[str, Any], Patch]:
    """`doc` with `patch` applied, and its inverse. A patch that doesn't apply, or raises the
    number of any kind of problem `doc` had (against `published`, every release's fields), is a
    422 listing the extra ones: a draft already invalid (an undo restores without validating)
    still takes a change that adds none. (A change may swap one problem for another of the same
    kind; validate and publish still report it.)"""
    after = _apply(doc, patch)
    errors = problems(after, published)
    if errors:
        # problems are matched without list positions, counted: a change that moves stages or
        # tasks moves the old problems' paths too (stages[1] → stages[2]), and still adds none
        # and as strict about missing values: raising them to errors adds no problem (issue 488)
        level = _checks(after).get("missing_values")
        same = doc
        if level is not None and isinstance(doc, dict):
            same = {**doc, "checks": {**_checks(doc), "missing_values": level}}
        old = Counter(_problem(e) for e in problems(same, published))
        new = []
        for e in errors:
            if old[_problem(e)] > 0:
                old[_problem(e)] -= 1
            else:
                new.append(e)
        if new:
            raise _invalid(new)
    return after, inverse(doc, after)


def _checks(doc: Any) -> dict[str, Any]:
    """The draft's `checks`; empty for a draft too malformed to have them."""
    checks = doc.get("checks") if isinstance(doc, dict) else None
    return checks if isinstance(checks, dict) else {}


_POSITION = re.compile(r"\[\d+\]")
_HINT = re.compile(r"; did you mean '[^']*'\?$")


def _problem(error: Any) -> tuple[str, str]:
    """An error as a problem of the draft, independent of where lists put it right now: in its
    path and in its message (e.g. "task id 'x' already used at flows[0].stages[0].tasks[1].id").
    Which ways leave a value empty (issue 488) isn't part of it: closing one of two adds none. Nor
    is the nearest name it suggests, which any new field can change (issue 469)."""
    message = _HINT.sub("", error.message.partition(MAY_BE_EMPTY)[0])
    return _POSITION.sub("[]", error.path), _POSITION.sub("[]", message)


def _model(doc: dict[str, Any] | None) -> WorkflowV1 | None:
    """With defaults filled in, so an unset default equals a set one; None: nothing published."""
    if doc is None:
        return None
    return WorkflowV1.model_validate(upgrade(dict(doc)), context={"structural_only": True})


def _outline(wf: WorkflowV1 | None) -> dict[str, Any]:
    """The parts the diff names by key. `draft_diff` compares the whole document."""
    if wf is None:  # nothing published yet
        return {
            "stages": {},
            "tasks": {},
            "fields": {},
            "rules": {},
            "blocks": {},
            "brief": {},
            "theme": None,
            "accent": None,
        }
    stages: dict[str, Any] = {}
    tasks: dict[str, Any] = {}
    for flow in wf.flows:
        for stage in flat_stage_models(wf, flow):
            where = f"{flow.key}.{stage.key}"
            placed = list(stage_tasks(stage, ""))
            # the stage without its tasks' bodies: their paths give their order and blocks; a
            # block (#215) by what it says itself (its steps are tasks here)
            stages[where] = stage.model_dump(exclude={"tasks"})
            stages[where]["tasks"] = {t.id: path for t, path, _ in placed}
            stages[where]["rule_steps"] = {
                x.id: [path, x.rule]
                for x, path, _ in stage_items(stage.tasks, "", Place(()))
                if isinstance(x, RuleStep)
            }
            stages[where]["blocks"] = {
                b.key: b.model_dump(
                    exclude={
                        "lanes": True,
                        "otherwise": True,
                        "branches": {"__all__": {"steps"}},
                        "steps": True,
                    }
                )
                for b, _, _ in stage_items(stage.tasks, "", Place(()))
                if isinstance(b, Parallel | Decision | ForEachBlock)
            }
            for t, _, _ in placed:
                tasks[t.id] = {**t.model_dump(), "stage": where}
    return {
        "stages": stages,
        "tasks": tasks,
        # publish stamps `since` and `required_from_version` (S2-25): not the draft's doing
        "fields": {
            k: f.model_dump(exclude={"since", "required_from_version"})
            for k, f in wf.fields.items()
        },
        "rules": {k: t.model_dump() for k, t in wf.rules.items()},
        "blocks": {p.key: p.model_dump()["regions"] for p in wf.apps.pages},
        "brief": {i.id: i.model_dump() for i in wf.brief.items},
        "theme": wf.apps.theme,
        "accent": wf.apps.accent,
    }


def _by_key(live: dict[str, Any], draft: dict[str, Any]) -> KeyChanges:
    return KeyChanges(
        added=sorted(draft.keys() - live.keys()),
        removed=sorted(live.keys() - draft.keys()),
        changed=sorted(k for k in draft.keys() & live.keys() if draft[k] != live[k]),
    )


def _changed(live: str | None, draft: str | None) -> ValueChange | None:
    return None if live == draft else ValueChange(live=live, draft=draft)


def diff(live: dict[str, Any] | None, draft: dict[str, Any]) -> DraftDiff:
    """The draft against the live release's workflow (None before the first publish)."""
    was, now = _model(live), _model(draft)
    assert now is not None
    if was is not None:  # carried out when it was published, which cleared the draft's (issue 332)
        was.org.moves = []
    old, new = _outline(was), _outline(now)
    blocks = _by_key(old["blocks"], new["blocks"])
    return DraftDiff(
        groups=draft_diff.groups(was, now),
        stages=_by_key(old["stages"], new["stages"]),
        tasks=_by_key(old["tasks"], new["tasks"]),
        fields=_by_key(old["fields"], new["fields"]),
        rules=_by_key(old["rules"], new["rules"]),
        brief=_by_key(old["brief"], new["brief"]),
        blocks=sorted(blocks.added + blocks.removed + blocks.changed),
        theme=_changed(old["theme"], new["theme"]),
        accent=_changed(old["accent"], new["accent"]),
    )


# --- the client's vault ----------------------------------------------------------------------

_CHANGE = (
    "id, at, author_owner_id, conversation_id, change_request_id, tool, patch, summary, undoes,"
    " after_sha256"
)
# The stored draft's sha256 over jsonb's own text form, which is the same for the same document.
_SHA = "encode(sha256(convert_to(workflow::text, 'UTF8')), 'hex')"
_DRAFT_SHA = f"(select {_SHA} from app.drafts where id = 1)"
STALE = "The draft changed since you read it; read it again"


async def _draft(conn: AsyncConnection, *, lock: bool = False) -> dict[str, Any]:
    sql = "select workflow from app.drafts where id = 1" + (" for update" if lock else "")
    doc = (await conn.execute(text(sql))).scalar_one_or_none()
    if doc is None:
        raise NotFound(NO_DRAFT)
    return doc


async def read(conn: AsyncConnection) -> tuple[dict[str, Any], str]:
    """The draft and its sha256 (as `after_sha256` logs it), from one statement."""
    row = (
        await conn.execute(text(f"select workflow, {_SHA} from app.drafts where id = 1"))
    ).one_or_none()
    if row is None:
        raise NotFound(NO_DRAFT)
    return row[0], row[1]


async def record_check(
    conn: AsyncConnection,
    draft_sha256: str,
    kind: str,
    flow_key: str | None,
    script: Any,
    paths: Sequence[str],
    ok: bool,
    created_by: UUID | None,
    release_sha256: str,
) -> None:
    """A sandbox run on the draft (#354): what it ran and the path ids it took.
    `release_sha256`: the digest of the draft as compiled, which its release keeps."""
    await conn.execute(
        text(
            "insert into app.draft_checks (draft_sha256, kind, flow_key, script, paths, ok,"
            " created_by, release_sha256) values (:sha, :kind, :flow, cast(:script as jsonb),"
            " :paths, :ok, :by, :release)"
        ),
        {
            "sha": draft_sha256,
            "kind": kind,
            "flow": flow_key,
            "script": json.dumps(script),
            "paths": list(paths),
            "ok": ok,
            "by": created_by,
            "release": release_sha256,
        },
    )


async def proved(conn: AsyncConnection, draft_sha256: str) -> set[str]:
    """The path ids the runs recorded on this draft took (#354)."""
    rows = await conn.execute(
        text("select distinct unnest(paths) from app.draft_checks where draft_sha256 = :sha"),
        {"sha": draft_sha256},
    )
    return set(rows.scalars())


async def proved_now(conn: AsyncConnection) -> set[str]:
    """`proved` for the draft as it is now, in one statement (#354)."""
    rows = await conn.execute(
        text(
            "select distinct unnest(c.paths) from app.draft_checks c join app.drafts d on d.id = 1"
            " and c.draft_sha256 = encode(sha256(convert_to(d.workflow::text, 'UTF8')), 'hex')"
        )
    )
    return set(rows.scalars())


async def proved_release(conn: AsyncConnection, release_sha256: str) -> set[str]:
    """The path ids the runs on any draft that compiles to this release took (issue 539)."""
    rows = await conn.execute(
        text("select distinct unnest(paths) from app.draft_checks where release_sha256 = :sha"),
        {"sha": release_sha256},
    )
    return set(rows.scalars())


async def _log(conn: AsyncConnection, after: dict[str, Any], change: dict[str, Any]) -> ChangeOut:
    """Write the patched draft and its change row (inside the caller's locked transaction)."""
    await conn.execute(
        text(
            "update app.drafts set workflow = cast(:w as jsonb), updated_at = now(),"
            " updated_by = :by where id = 1"
        ),
        {"w": json.dumps(after), "by": change["author_owner_id"]},
    )
    params = {"conversation_id": None, "change_request_id": None, "undoes": None, **change}
    params["patch"], params["inverse"] = json.dumps(params["patch"]), json.dumps(params["inverse"])
    result = await conn.execute(
        text(
            "insert into app.draft_changes (author_owner_id, conversation_id, change_request_id,"
            " tool, patch, inverse, summary, undoes, after_sha256) values (:author_owner_id,"
            " :conversation_id, :change_request_id, :tool, cast(:patch as jsonb),"
            f" cast(:inverse as jsonb), :summary, :undoes, {_DRAFT_SHA}) returning {_CHANGE}"
        ),
        params,
    )
    return ChangeOut(**result.mappings().one())


Check = Callable[[AsyncConnection, dict[str, Any], dict[str, Any]], Awaitable[None]]
"""Refuses a change (raises) by what the database holds, given the draft before and after it."""


async def _change(
    conn: AsyncConnection,
    doc: dict[str, Any],
    change: dict[str, Any],
    check: Check | None = None,
) -> ChangeOut | None:
    """Validate and log one change to `doc`, the draft as locked by the caller; None when the
    patch changes nothing (nothing is logged). `check` runs on the end result, in the same
    transaction as the save."""
    after, undo_patch = patched(doc, change["patch"], await releases.published_fields(conn))
    if _canonical(after) == _canonical(doc):
        return None
    if check is not None:
        await check(conn, doc, after)
    return await _log(conn, after, {**change, "inverse": undo_patch})


async def apply_change(
    ctx: ClientContext,
    author: UUID,
    tool: str,
    patch: Patch | Callable[[dict[str, Any]], Patch],
    summary: str,
    conversation_id: UUID | None = None,
    change_request_id: UUID | None = None,
    draft_sha256: str | None = None,
    check: Check | None = None,
) -> ChangeOut | None:
    """Apply and log one change; None when the patch changes nothing (nothing is logged). A patch
    that points into lists (the agent's tools, #36) is a function of the draft, built from the
    locked one, so a change landing just before can't shift what it points at. With
    `draft_sha256`, the sha256 of the draft the caller read, a draft changed since is a 409: the
    change would overwrite an edit the caller hasn't seen. `check` may still refuse the change
    once it is known to be valid (it uses the connection it is given: never a second one)."""
    async with ctx.db.begin() as conn:
        doc = await _draft(conn, lock=True)
        if draft_sha256 is not None and (await read(conn))[1] != draft_sha256:
            raise Conflict(STALE)
        if change_request_id is not None and await answered(conn, change_request_id):
            raise Conflict(ANSWERED)
        return await _change(
            conn,
            doc,
            {
                "author_owner_id": author,
                "conversation_id": conversation_id,
                "change_request_id": change_request_id,
                "tool": tool,
                "patch": patch(doc) if callable(patch) else patch,
                "summary": summary,
            },
            check,
        )


_LOGGED = (
    "id, at, patch, inverse, summary, author_owner_id, conversation_id, tool, undoes, after_sha256,"
    f" after_sha256 = {_DRAFT_SHA} as current"
)
_STANDS = "undoes is null and not exists (select from app.draft_changes u where u.undoes = c.id)"
_WHOLE = """{0}.undoes is null and {0}.patch @> '[{{"op": "replace", "path": ""}}]'"""
"""A change that put another draft in place of the whole one (`reset_draft`)."""
IN_DRAFT = (
    f"c.{_STANDS} and not exists (select from app.draft_changes w where w.id > c.id"
    f" and {_WHOLE.format('w')}"
    " and not exists (select from app.draft_changes b where b.undoes = w.id))"
)
"""Of a change `c`: it is in the draft, neither undone nor replaced with the rest of it."""
IN_RELEASE = (
    "coalesce(r.last_change_id, 0) >= c.id"  # null: published before anything was changed
    " and not exists (select from app.draft_changes w where w.id > c.id"
    f" and w.id <= r.last_change_id and (w.undoes = c.id or ({_WHOLE.format('w')}"
    " and not exists (select from app.draft_changes b where b.undoes = w.id"
    " and b.id <= r.last_change_id))))"
)
"""Of a change `c` and a release `r`: it was in the draft when `r` was published, neither undone nor
replaced by then. What an undo brought back since was in no release made meanwhile."""
RELEASED = f"exists (select from app.releases r where {IN_RELEASE})"
"""Of a change `c`: some release was published while it was in the draft."""
OUTSIDE = (
    "The draft was changed outside the change log after this change (reseeded or edited directly),"
    " so it can't be undone"
)


def _named(row: Mapping[str, Any], author: UUID) -> str:
    """A change as a refusal names it: which, what it did, whose and when."""
    if row["author_owner_id"] != author:
        who = "another owner"
    elif row["conversation_id"] is not None:
        who = "you, in a console conversation"
    else:
        who = "you, over MCP" if row["tool"].startswith("mcp:") else "you"
    return f"change {row['id']} {row['summary']!r} ({who}, {row['at']:%d %b %H:%M} UTC)"


async def _to_undo(
    conn: AsyncConnection,
    author: UUID,
    own_only: bool,
    change_id: int | None,
    conversation_id: UUID | None,
    via: str | None,
) -> Mapping[str, Any]:
    """The change `undo` takes back: the one asked for, else the newest not yet undone, of the
    conversation when there is one (issue 534)."""
    open_ = _STANDS
    where, params = open_, {}
    if change_id is not None:
        where, params = "id = :id", {"id": change_id}
    elif conversation_id is not None:
        where, params = f"{open_} and conversation_id = :c", {"c": conversation_id}
    found = await conn.execute(
        text(
            f"select {_LOGGED}, not ({open_}) as closed"
            f" from app.draft_changes c where {where} order by id desc limit 1"
        ),
        params,
    )
    row = found.mappings().one_or_none()
    if row is None:
        if change_id is not None:
            raise NotFound(f"No change {change_id} in this draft's log")
        if conversation_id is not None:
            raise Conflict(
                "Nothing to undo: this conversation has changed nothing that still stands. To undo"
                " a change made elsewhere, give its change_id (list_changes)"
            )
        raise Conflict("Nothing to undo")
    if change_id is not None and row["closed"]:
        why = "is an undo itself" if row["undoes"] is not None else "is undone already"
        raise Conflict(f"Change {change_id} {why}")
    if own_only and row["author_owner_id"] != author:
        which = "The last change" if change_id is None else f"Change {change_id}"
        raise Conflict(f"{which} was made by someone else; undo it in the console")
    if change_id is None and conversation_id is None and via is not None:
        # a caller with no session of its own, maybe one of several: which change is its is unknown
        raise Conflict(
            "Give the change_id of the change to undo: your edit answered it, and list_changes has"
            f" them all. The newest that still stands is {_named(row, author)}"
        )
    return row


async def _later(conn: AsyncConnection, row: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Every change logged after `row`, undos too, newest first; `open`: it still stands."""
    found = await conn.execute(
        text(
            f"select {_LOGGED}, undoes is null and not exists (select from app.draft_changes u"
            " where u.undoes = c.id) as open"
            " from app.draft_changes c where id > :id order by id desc"
        ),
        {"id": row["id"]},
    )
    return list(found.mappings().all())


def _without(
    doc: dict[str, Any], base: dict[str, Any], earlier: dict[str, Any], published: Sequence[dict]
) -> tuple[dict[str, Any], Patch]:
    """`doc` without the change that made `base` of `earlier`, and the patch for it. 409 when
    `doc` differs from `base` where the change was, or needs what it brought."""
    try:
        after = rebase.without(base, earlier, doc)
    except rebase.Moved as e:
        raise Conflict(f"it changed the same part, {e.path}") from None
    patch = inverse(after, doc)
    try:
        patched(doc, patch, published)
    except UnprocessableContent as e:
        why = "; ".join(f"{x.path}: {x.message}" for x in (e.errors or [])[:3])
        raise Conflict(f"the draft needs it now: {why}") from None
    return after, patch


def _in_the_way(
    doc: dict[str, Any],
    base: dict[str, Any],
    earlier: dict[str, Any],
    later: Sequence[Mapping[str, Any]],
    published: Sequence[dict],
    why: str,
) -> tuple[Mapping[str, Any], str]:
    """The change after which `_without` was refused (`why`: as it is for `doc`), and why."""
    apart, at = [], doc  # how many of `later` to take back for the part to be as `base` has it
    for n in range(len(later) + 1):
        try:
            rebase.without(base, earlier, at)
            if not apart and n:  # it was the part itself, and later[n - 1] changed it
                return later[n - 1], why
            apart.append(n)
        except rebase.Moved as e:
            if not apart:
                why = f"it changed the same part, {e.path}"
        if n < len(later):
            at = _apply(at, later[n]["inverse"])
    # something built on it. By halves: each try validates a whole draft, `base` needs none
    no, ok, at = 0, len(apart) - 1, doc
    while ok - no > 1:
        half = (ok + no) // 2
        then = at
        for x in later[apart[no] : apart[half]]:
            then = _apply(then, x["inverse"])
        try:
            _without(then, base, earlier, published)
            ok = half
        except Conflict as e:
            no, at, why = half, then, e.detail or why
    between = later[apart[no] : apart[ok]]
    return next((x for x in reversed(between) if x["open"]), between[0]), why


def _reach_back(
    doc: dict[str, Any],
    base: dict[str, Any],
    row: Mapping[str, Any],
    author: UUID,
    later: Sequence[Mapping[str, Any]],
    published: Sequence[dict],
) -> tuple[dict[str, Any], Patch]:
    """`doc` without `row`, a change others were made after, `base` being the draft it left, and
    the patch for it: theirs stay. 409, naming the one in the way, when one touched the same part
    or builds on it."""
    earlier = _apply(base, row["inverse"])
    try:
        after, patch = _without(doc, base, earlier, published)
        # one may have put the same value back: the draft doesn't show it, the log does
        ours, at, first, why = rebase.changed(earlier, base), doc, None, "it changed the same part"
        for x in later:
            then = _apply(at, x["inverse"])
            if x["open"] and any(
                a[: len(b)] == b[: len(a)] for a in rebase.changed(then, at) for b in ours
            ):
                first = x
            at = then
        if first is None:
            return after, patch
    except Conflict as e:
        first, why = _in_the_way(doc, base, earlier, later, published, e.detail or "")
    then = "Undo that one first, or make" if first["open"] else "Make"  # an undo isn't undone
    raise Conflict(
        f"Can't undo {row['summary']!r} by itself: {_named(first, author)} came after it, and"
        f" {why}. {then} the change you want as a new edit"
    )


def _back(doc: dict[str, Any], later: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The draft as it was before `later`, newest first; None when the log doesn't lead there."""
    try:
        for x in later:
            doc = _apply(doc, x["inverse"])
    except UnprocessableContent:
        return None
    return doc


def _outside(later: Sequence[Mapping[str, Any]]) -> Conflict:
    """Why the log doesn't lead back: a publish that carried org moves out clears them for good."""
    for x in later:
        if x["tool"] == "publish":
            return Conflict(
                f"{x['summary']!r} came after this change: people have moved, so what was changed"
                " before it can't be undone. Make the change you want as a new edit"
            )
    return Conflict(OUTSIDE)


async def _is_draft(conn: AsyncConnection, doc: dict[str, Any], sha256: str) -> bool:
    """Whether `doc` is the draft a change left, by the sha256 its row keeps."""
    same = await conn.execute(
        text("select encode(sha256(convert_to(cast(:w as jsonb)::text, 'UTF8')), 'hex') = :sha"),
        {"w": json.dumps(doc), "sha": sha256},
    )
    return bool(same.scalar_one())


async def _nobody_left_behind(
    conn: AsyncConnection, row: Mapping[str, Any], doc: dict[str, Any], after: dict[str, Any]
) -> None:
    """The check `remove_department` and `set_levels` make: an undo that takes away a department
    or a level people are in, with no org move for them, is a 409."""
    from zm_api.agent import tools  # it imports this module

    try:
        await tools.nobody_left_behind(conn, doc, after)
    except UnprocessableContent as e:
        raise Conflict(f"Can't undo {row['summary']!r}: {e.detail}") from None


async def undo(
    ctx: ClientContext,
    author: UUID,
    *,
    own_only: bool = False,
    change_id: int | None = None,
    conversation_id: UUID | None = None,
    via: str | None = None,
) -> ChangeOut:
    """Undo a change not yet undone (undos themselves aren't undone): `change_id`, else the newest
    of the conversation `conversation_id`, else the newest of all. What was changed after it stays:
    409 when a later change touched the same part or builds on it, naming that change (issue 534).
    409 too if there is none, if the draft was written outside the log since that change, or if
    undoing it would delete or retype a published field. With `own_only` (the agent's), also if the
    change is another owner's; an outside caller (`via`) must name the change."""
    async with ctx.db.begin() as conn:
        doc = await _draft(conn, lock=True)
        row = await _to_undo(conn, author, own_only, change_id, conversation_id, via)
        return await _take_back(conn, author, doc, row, conversation_id)


NO_CHANGES = "Apply the request with the agent first: no edit in the draft is linked to it"
ANSWERED = (
    "The owner has just answered this change request, so nothing more goes in the draft for it."
    " Stop applying it"
)


async def answered(conn: AsyncConnection, change_request_id: UUID) -> bool:
    """Whether an owner answered the request (`answer_request`)."""
    found = await conn.execute(
        text("select 1 from app.decided_requests where change_request_id = :cr"),
        {"cr": change_request_id},
    )
    return found.first() is not None


async def undo_request(ctx: ClientContext, author: UUID, change_request_id: UUID) -> int:
    """Take a change request's edits back out of the draft, newest first, as `undo` does each: all
    of them, or none with its 409 (issue 700). How many; 0 when none still stands, so a repeat
    after a crash is safe."""
    async with ctx.db.begin() as conn:
        return await _undo_request(conn, author, change_request_id)


async def answer_request(
    ctx: ClientContext,
    author: UUID,
    change_request_id: UUID,
    answer: Literal["approve", "reject", "keep"],
) -> int:
    """The draft's part of an owner's answer to a change request, under the draft's lock: a reject
    takes its edits out first, `keep` rejects it and leaves them, and an approval needs one (409).
    From then on no edit is made for it, not even by a turn of the agent already running. How many
    of its edits stand."""
    async with ctx.db.begin() as conn:
        await _draft(conn, lock=True)
        if answer == "reject":
            await _undo_request(conn, author, change_request_id)
        left = len(await _standing_of(conn, change_request_id))
        if answer == "approve" and not left:
            raise Conflict(NO_CHANGES)
        await conn.execute(
            text(
                "insert into app.decided_requests (change_request_id) values (:cr)"
                " on conflict do nothing"
            ),
            {"cr": change_request_id},
        )
        return left


async def reopen_requests(ctx: ClientContext, change_request_ids: Sequence[UUID]) -> None:
    """Requests in review again: edits may be made for them."""
    async with ctx.db.begin() as conn:
        await conn.execute(
            text("delete from app.decided_requests where change_request_id = any(:ids)"),
            {"ids": list(change_request_ids)},
        )


async def _standing_of(
    conn: AsyncConnection, change_request_id: UUID
) -> Sequence[Mapping[str, Any]]:
    """The request's edits in the draft (`IN_DRAFT`), newest first."""
    found = await conn.execute(
        text(
            f"select {_LOGGED} from app.draft_changes c"
            f" where change_request_id = :cr and {IN_DRAFT} order by id desc"
        ),
        {"cr": change_request_id},
    )
    return found.mappings().all()


async def _undo_request(conn: AsyncConnection, author: UUID, change_request_id: UUID) -> int:
    taken = 0
    while True:
        doc = await _draft(conn, lock=True)
        rows = await _standing_of(conn, change_request_id)  # read again: each undo is a new draft
        if not rows:
            return taken
        await _take_back(conn, author, doc, rows[0], None)
        taken += 1


async def _take_back(
    conn: AsyncConnection,
    author: UUID,
    doc: dict[str, Any],
    row: Mapping[str, Any],
    conversation_id: UUID | None,
) -> ChangeOut:
    """`doc`, the locked draft, without the change `row`, saved and logged; or a 409."""
    later = await _later(conn, row)
    if row["current"] and not any(x["open"] for x in later):
        patch = row["inverse"]
        after = _apply(doc, patch)  # exactly the earlier state: not validated again
        # except against a release published since: every later publish would refuse the draft
        published = await releases.published_fields(conn)
        had = versioning.errors(published, doc)
        brought = [e.message for e in versioning.errors(published, after) if e not in had]
        if brought:
            raise Conflict(f"Can't undo {row['summary']!r}: " + "; ".join(brought))
    else:
        if not later or not later[0]["current"]:
            raise Conflict(OUTSIDE)
        # off the event loop: whole drafts are patched and validated
        base = await asyncio.to_thread(_back, doc, later)
        if base is None or not await _is_draft(conn, base, row["after_sha256"]):
            raise _outside(later)
        published = await releases.published_fields(conn)
        after, patch = await asyncio.to_thread(
            _reach_back, doc, base, row, author, later, published
        )
    await _nobody_left_behind(conn, row, doc, after)
    return await _log(
        conn,
        after,
        {
            "author_owner_id": author,
            "conversation_id": conversation_id,
            "tool": "undo",
            "patch": patch,
            "inverse": inverse(doc, after),
            "summary": f"Undo: {row['summary']}",
            "undoes": row["id"],
        },
    )


@dataclass(frozen=True)
class Findings:
    """Why Publish refuses a draft as it stands."""

    problems: list[Error]
    empty: list[Error]
    """Flows with no stage and stages with no step (issue 536)."""
    waiting: list[Error]
    """What the owner decides in Publish: a type change (#66), values cases share (#481)."""


async def findings(ctx: ClientContext) -> Findings:
    from zm_api import decisions  # decisions imports this module

    async with ctx.db.connect() as conn:
        doc = await _draft(conn)
        published = await releases.published_fields(conn)
        decided = await decisions.load(conn)
    found, empty = problems(doc, published), empty_errors(doc)
    if not isinstance(doc, dict):
        return Findings(found, empty, [])
    waiting = versioning.pending(published, doc, decided)
    if not found and not empty and not waiting and any(f.get("unique") for f in doc["flows"]):
        from zm_api import uniques  # it imports this module

        waiting = [
            Error(f"unique.{g.rule}", f"{g.label}: cases already share a value; decide in Publish")
            for g in await uniques.listed(ctx)
            if not g.decided
        ]
    return Findings(found, empty, waiting)


async def validate_draft(ctx: ClientContext) -> list[FieldError]:
    """`problems`, then the type changes the owner hasn't confirmed yet (#66): publish refuses
    both, while a draft change is only refused for the first (the agent may make a compatible
    type change; the owner decides on it)."""
    found = await findings(ctx)
    return _errors(found.problems + found.empty + found.waiting)


async def draft_warnings(ctx: ClientContext) -> list[FieldError]:
    """Advice (issue 249: a watch no stage can set off; issue 498: combinations no row of a rule
    table covers; issue 479: an answer a form must have that also blocks Reject; S3-43: a page
    that doesn't look finished;
    #350: what the draft is missing; issue 488: a value a rule or `show` reads that may be empty;
    issue 477: two steps that may be open at once fill the same field);
    none for a draft that isn't valid."""
    async with ctx.db.connect() as conn:
        doc = await _draft(conn)
    try:
        wf = WorkflowV1.model_validate(upgrade(doc), context={"draft": True})
    except (SchemaVersionError, ValueError):
        return []
    return _errors(
        watch_warnings(wf)
        + start_rule_warnings(wf)
        + table_warnings(wf)
        + tight_targets(wf)
        + must_be_warnings(wf)
        + page_warnings(wf)
        + priority_warnings(wf)
        + limit_warnings(wf)
        + missing_values(wf)
        + shared_fields(wf)
        + gap_errors(wf)
    )


def gap_errors(doc: WorkflowV1 | dict[str, Any]) -> list[Error]:
    """The draft's coverage gaps (#350) as problems, each saying which tool closes it. What they
    stop is `zm_api.checks`' to say."""
    return [Error(g.path, f"{g.message} (fix with {g.tool})") for g in coverage(doc)]


async def diff_vs_live(ctx: ClientContext) -> DraftDiff:
    async with ctx.db.connect() as conn:
        draft = await _draft(conn)
        live = await releases.active_release(conn)
    try:
        return diff(live.workflow if live else None, draft)
    except (SchemaVersionError, ValueError) as e:  # ValidationError is a ValueError
        raise UnprocessableContent(
            f"The draft can't be compared with the live release: {e}"
        ) from None


# --- API: /owner/clients/{client_id}/draft ---------------------------------------------------


async def owner_client(client_id: UUID, request: Request) -> ClientContext:
    """The path's client (the owner router has checked the token)."""
    async with request.app.state.platform.engine().connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    return await request.app.state.resolver.context(row)


OwnedClient = Annotated[ClientContext, Depends(owner_client)]


class ThemeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    theme: str | None = None
    """Theme preset key (D19), checked as the draft's `apps.theme`."""
    accent: str | None = None
    """The client's default accent; null = the preset's own."""
    backdrop: Backdrop | None = None
    """The moving background behind every page (D19c); null = none."""


class KpiScopeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    kpi_scope: Literal["viewer", "client", "switchable"] | None
    """Whose cases the client's KPIs count (S3-41): `viewer`, each person's own (their case
    list's); `client`, every case; `switchable`, each person picks. Null: back to `viewer`."""


routes = owner_router()
DRAFT = "/clients/{client_id}/draft"


async def draft_out(ctx: ClientContext) -> DraftOut:
    async with ctx.db.connect() as conn:
        result = await conn.execute(
            text(
                "select workflow, template_key, base_version, updated_at, updated_by"
                " from app.drafts where id = 1"
            )
        )
        row = result.mappings().one_or_none()
    if row is None:
        raise NotFound(NO_DRAFT)
    return DraftOut(**row)


@routes.get(DRAFT)
async def get_draft(ctx: OwnedClient) -> DraftOut:
    """The client's draft `workflow.json`."""
    return await draft_out(ctx)


async def changes(
    conn: AsyncConnection, limit: int, standing_of: UUID | None = None
) -> list[ChangeOut]:
    """The change log, newest first; `standing_of`: only what that conversation changed and nobody
    has undone."""
    where, params = "", {"n": limit}
    if standing_of is not None:
        where = f" where c.conversation_id = :c and {_STANDS}"
        params |= {"c": standing_of}
    result = await conn.execute(
        text(f"select {_CHANGE} from app.draft_changes c{where} order by id desc limit :n"), params
    )
    return [ChangeOut(**r) for r in result.mappings()]


@routes.get(DRAFT + "/changes")
async def list_changes(
    ctx: OwnedClient,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    standing_of: UUID | None = None,
) -> list[ChangeOut]:
    """The change log, newest first. `standing_of`: only what that conversation changed and nobody
    has undone, however long ago (issue 534)."""
    async with ctx.db.connect() as conn:
        return await changes(conn, limit, standing_of)


@routes.post(DRAFT + "/undo")
async def undo_change(
    ctx: OwnedClient,
    owner: OwnerCtx,
    request: Request,
    change_id: Annotated[int | None, Query(ge=1)] = None,
) -> DraftOut:
    """Undo one change, `change_id`, and keep what came after it; without it, the newest not yet
    undone. 409 when there is none or it can't be undone (a later change touched the same part or
    builds on it, the draft was written outside the log since, or a published field would be deleted
    or retyped)."""
    from zm_api import cr_review  # it imports this module

    await undo(ctx, owner.owner_id, change_id=change_id)
    reopened = await cr_review.reopen_undone(ctx, request.app.state.platform.engine())
    return (await draft_out(ctx)).model_copy(update={"reopened": reopened})


@routes.get(DRAFT + "/diff")
async def get_diff(ctx: OwnedClient) -> DraftDiff:
    """The draft against the active release (everything is added before the first publish)."""
    return await diff_vs_live(ctx)


@routes.get(DRAFT + "/live")
async def get_live(ctx: OwnedClient) -> LiveOut | None:
    """The active release's `workflow.json`, which the console's canvas marks the draft's changes
    against; null before the first publish."""
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
    return live and LiveOut(version=live.version, workflow=live.workflow)


@routes.get(DRAFT + "/validate")
async def get_validation(ctx: OwnedClient) -> list[FieldError]:
    """Every problem in the draft; empty when it is valid."""
    return await validate_draft(ctx)


@routes.patch(DRAFT + "/theme")
async def set_theme(body: ThemeIn, ctx: OwnedClient, owner: OwnerCtx) -> DraftOut:
    """The client's theme preset, default accent (D19) and default background (D19c); only the keys
    sent change."""
    look = body.model_dump(exclude_unset=True)
    said = {**look, **({"backdrop": body.backdrop or "none"} if "backdrop" in look else {})}
    summary = "; ".join(f"{k.title()}: {v or 'preset default'}" for k, v in said.items())
    async with ctx.db.begin() as conn:
        # the patch is built from the locked draft (`apps` may be missing), never a stale copy
        before = await _draft(conn, lock=True)
        after = {**before, "apps": {**before.get("apps", {}), **look}}
        patch = jsonpatch.make_patch(before, after).patch
        change = {"author_owner_id": owner.owner_id, "tool": "set_theme", "patch": patch}
        await _change(conn, before, {**change, "summary": summary})
    return await draft_out(ctx)


@routes.patch(DRAFT + "/kpi-scope")
async def set_kpi_scope(body: KpiScopeIn, ctx: OwnedClient, owner: OwnerCtx) -> DraftOut:
    """Whose cases the client's KPIs count (S3-41), as the agent's `set_kpi_scope` sets it."""
    async with ctx.db.begin() as conn:
        before = await _draft(conn, lock=True)
        after = {k: v for k, v in before.items() if k != "kpi_scope"}
        if body.kpi_scope is not None:
            after["kpi_scope"] = body.kpi_scope
        patch = jsonpatch.make_patch(before, after).patch
        change = {"author_owner_id": owner.owner_id, "tool": "set_kpi_scope", "patch": patch}
        await _change(
            conn, before, {**change, "summary": f"KPI scope: {body.kpi_scope or 'viewer'}"}
        )
    return await draft_out(ctx)
