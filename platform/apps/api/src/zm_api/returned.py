"""A step that comes back (issue 474): its earlier submission, and who sent it back.

A step sent back, looped back or repaired is a new engine task, so what was submitted on it before
is found by its case and step and, inside a for-each block, its item (`app.submissions.item`,
client vault 0067). A step first reached has none, and none of this applies.

- **The form opens** with what the step's `on_return` says: that submission's answers (the
  default), the case's latest values of its fields, or nothing. A value of the step that was
  corrected since, moved with a reassignment or given as a missing detail is the newer answer.
  Inside a for-each the case's latest value of a field the block fills may be another item's, so
  those are always the item's own earlier ones.
- **Never prefilled**: a field hidden from the user, one the form no longer has or whose value it no
  longer takes (a newer release), a computed field, the decision and its comment.
- **Files** are the earlier submission's committed versions: keeping one makes no new version, and
  only this step's own are given back (`tasks.step_documents`, which the save and the submit check
  too).
- **An approval step** gets the round before of the step it approves, read-only, without what is
  hidden from the approver.

It is only what the form opens with: it is saved or submitted by the holder, as any answer.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, reassign, tasks
from zm_api.context import ClientContext
from zm_schema import forms as form_rules


@dataclass(frozen=True)
class Earlier:
    by_name: str
    at: datetime
    latest: bool = False
    """The form opens with the case's latest values instead."""
    form: dict[str, Any] | None = None
    values: dict[str, Any] = dc_field(default_factory=dict)
    """With `form`, on an approval step: what to show in it, read-only."""


@dataclass(frozen=True)
class By:
    by_name: str
    at: datetime
    comment: str | None


@dataclass(frozen=True)
class Returned:
    answers: dict[str, Any] = dc_field(default_factory=dict)
    """What the step's form opens with."""
    earlier: Earlier | None = None
    by: By | None = None


async def _sent(conn: AsyncConnection, view: tasks.TaskView, key: str, skip: int = 0) -> Any:
    """The latest submission of step `key` on the case (of the same item, inside a for-each), or
    the one `skip` before it; None without one, or when its item can't be told."""
    item = view.item.item_key
    if item is None and tasks.for_each_field(view.release.workflow, key) is not None:
        return None
    return (
        await conn.execute(
            text(
                "select s.values, s.created_at, u.name from app.submissions s"
                " left join app.users u on u.id = s.submitted_by"
                " where s.case_id = :c and s.task_def_key = :k and s.status = 'committed'"
                " and s.item is not distinct from cast(:item as text)"
                " order by s.created_at desc, s.id desc limit 1 offset :skip"
            ),
            {"c": view.case.id, "k": key, "item": item, "skip": skip},
        )
    ).first()


async def _since(
    conn: AsyncConnection, view: tasks.TaskView, fields: list[str], at: datetime
) -> dict[str, Any]:
    """The latest value of each field set on the case by no submission after `at`: a correction, a
    reassignment's new person, a missing detail."""
    rows = await conn.execute(
        text(
            "select distinct on (field) field, value from app.case_values"
            " where case_id = :c and field = any(:f) and submission_id is null and at > :at"
            " order by field, at desc, id desc"
        ),
        {"c": view.case.id, "f": fields, "at": at},
    )
    return {r.field: r.value for r in rows}


def _on_return(view: tasks.TaskView) -> str:
    flow = tasks._flow(view.release.workflow, view.case.flow)
    return reassign.step_settings(flow, view.form_key).get("on_return") or "previous_answers"


def _openable(view: tasks.TaskView, values: Mapping[str, Any]) -> dict[str, Any]:
    """Those of `values` the user's form may open with."""
    schema = view.form["schema"]
    props = schema.get("properties", {})
    out = {
        k: v
        for k, v in values.items()
        if v is not None
        and k in props
        and k not in view.hidden
        and k not in (f"{view.form_key}_outcome", f"{view.form_key}_comment")
        and props[k].get("x-zm-type") not in ("computed", "outcome")
    }
    gone = form_rules.misfits(schema, out)
    return {k: v for k, v in out.items() if k not in gone}


async def _unsent(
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


async def _own_files(
    ctx: ClientContext, user_id: UUID, view: tasks.TaskView, values: dict[str, Any]
) -> dict[str, Any]:
    """`values` with only the files this step may keep (`tasks.step_documents`)."""
    keys = tasks._document_keys(view.form, values)
    if not keys:
        return values
    mine = await tasks.step_documents(ctx, view, user_id, keys)
    out = dict(values)
    for field in tasks.document_fields(view.form):
        if field not in out:
            continue
        kept = [f for f in tasks._files(out[field]) if f in mine.get(field, [])]
        if not kept:
            del out[field]
        elif isinstance(out[field], list):
            out[field] = kept
    return out


async def _sent_back(conn: AsyncConnection, view: tasks.TaskView, after: datetime) -> By | None:
    """The latest decision, or repair, since `after` that brings this step back."""
    wf, key = view.release.workflow, view.form_key
    rows = (
        await conn.execute(
            text(
                "select s.task_def_key, s.outcome, s.comment, s.updated_at as at, s.item, u.name"
                " from app.submissions s left join app.users u on u.id = s.submitted_by"
                " where s.case_id = :c and s.status = 'committed' and s.created_at > :at"
                " order by s.created_at desc, s.id desc"
            ),
            {"c": view.case.id, "at": after},
        )
    ).all()
    repairs = (
        await conn.execute(
            text(
                "select r.action, r.stage, r.reason, r.by_kind, r.at, r.effects, u.name"
                " from app.case_repairs r left join app.users u on u.id = r.by_user"
                " where r.case_id = :c and r.action <> 'skip' and r.at > :at"
                " order by r.at desc, r.id desc"
            ),
            {"c": view.case.id, "at": after},
        )
    ).all()
    found = []
    for d in rows:
        other = d.item != view.item.item_key and tasks.for_each_field(wf, d.task_def_key)
        if not other and approvals.goes_back_over(wf, d.task_def_key, d.outcome, key):
            found.append(By(d.name or tasks.UNKNOWN_PERSON, d.at, d.comment))
            break
    flow = tasks._flow(wf, view.case.flow)
    stages = [s["key"] for s in flow["stages"]] if flow else []
    here = stages.index(view.item.stage) if view.item.stage in stages else -1
    via = flow["stages"][here].get("via") if flow and here >= 0 else None
    for r in repairs:
        # moved to its stage, or to one before it; or, issue 550, it was reopened, comes again
        # after the step that was, or its stage started again
        if (
            (r.action != "step" and r.stage in stages[: here + 1])
            or key in r.effects.get("steps", [])
            or (via or view.item.stage) in r.effects.get("started", [])
        ):
            name = "Owner" if r.by_kind == "owner" else r.name or tasks.UNKNOWN_PERSON
            found.append(By(name, r.at, r.reason))
            break
    return max(found, key=lambda b: b.at, default=None)


async def named(
    ctx: ClientContext, view: tasks.TaskView, values: Mapping[str, Any]
) -> dict[str, Any]:
    """`values` for a read-only form: people by name."""
    defs = view.release.workflow.get("fields", {})
    people = tasks.person_ids(defs, values)
    if not people:
        return dict(values)
    async with ctx.db.connect() as conn:
        return tasks.named(defs, values, await tasks.names_of(conn, people))


async def _round_before(
    ctx: ClientContext, view: tasks.TaskView, step: approvals.Step
) -> Earlier | None:
    """For an approver: what was submitted on the step they approve before what they approve now."""
    base = step.task["id"]
    form = view.release.forms.get(base)
    if form is None:
        return None
    async with ctx.db.connect() as conn:
        sent = await _sent(conn, view, base, skip=1)
    if sent is None:
        return None
    unseen = {*view.hidden, f"{base}_outcome", f"{base}_comment"}
    form = tasks.visible_form(form, view.me.levels, unseen)
    # its `show` panel would read as the values of that round
    schema = {k: v for k, v in form["schema"].items() if k != "x-zm-show"}
    props = schema.get("properties", {})
    seen = {
        k: v
        for k, v in sent.values.items()
        if v is not None and k in props and k not in view.hidden
    }
    return Earlier(
        sent.name or tasks.UNKNOWN_PERSON,
        sent.created_at,
        form={**form, "schema": schema},
        values=await named(ctx, view, seen),
    )


async def for_view(ctx: ClientContext, user_id: UUID, view: tasks.TaskView) -> Returned:
    """What an open step has from its earlier rounds, for this user."""
    wf, key = view.release.workflow, view.form_key
    step = approvals.step_of(wf, key)
    if step is not None:
        return Returned(earlier=await _round_before(ctx, view, step))
    async with ctx.db.connect() as conn:
        sent = await _sent(conn, view, key)
        unsent = await _unsent(conn, user_id, view, sent.created_at if sent else None)
        if sent is None and unsent is None:
            return Returned()
        by = await _sent_back(conn, view, (sent.created_at if sent else unsent.updated_at))
        mode = _on_return(view)
        if mode == "empty":
            return Returned(by=by)
        saved = dict(unsent.values) if unsent else {}
        if sent is None:
            return Returned(await _own_files(ctx, user_id, view, _openable(view, saved)), by=by)
        # another item's too, inside a for-each: only the item's own submission tells
        shared = sorted(set(view.form["schema"].get("properties", {})) - tasks.each_filled(wf, key))
        latest = mode == "latest_values"
        newer = (
            await tasks.latest_values(conn, view.case.id, shared)
            if latest
            else await _since(conn, view, shared, sent.created_at)
        )
    before = {k: v for k, v in sent.values.items() if not latest or k not in shared}
    answers = await _own_files(ctx, user_id, view, _openable(view, before | newer | saved))
    return Returned(
        answers, Earlier(sent.name or tasks.UNKNOWN_PERSON, sent.created_at, latest), by
    )
