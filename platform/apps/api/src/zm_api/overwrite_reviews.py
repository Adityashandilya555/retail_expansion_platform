"""An answer one person replaced although another saved it while both had a step open (issue 644,
part B). The second person is shown both (issue 477); where a rule of the flow reads the field they
also say why. The case goes on with their answer, the first person is told, and the client's admins
see it under Needs attention, as does whoever may correct the field on the case's page.

It is **argued** (`argued`) only between two people whose steps were open together: the value there
came with a step a person sent after this one opened. A supervisor or a step that confirms it opens
later and changes it freely. Not for a `last_wins` field, one a for-each fills, nor one no rule
reads.

A review is closed by accepting it; it is over as well once the field was corrected, or the case
ended or was archived, which is read from those and never written here. One of a step the engine
didn't take is never shown."""

from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import notifications
from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_api.operaton import time_of
from zm_schema.models import WorkflowV1
from zm_schema.overwrite import rules_reading
from zm_schema.versioning import upgrade

if TYPE_CHECKING:
    from zm_api import tasks

KIND = "answer_replaced"
"""The event that tells the first person."""
SKEW = timedelta(seconds=2)
"""The step's opening is by the engine's clock, and the other's sending by the database's. What a
step opens after was sent just before it, and its answers are saved just after."""
NOT_A_PERSON = ("integration:", "event:", "rule:")
"""The form keys of the submissions no person made."""


class OverwriteOut(BaseModel):
    """An answer replaced by another person's, for somebody to accept or correct (issue 644)."""

    model_config = ConfigDict(
        use_attribute_docstrings=True, json_schema_serialization_defaults_required=True
    )

    id: int
    field: str
    label: str
    hidden: bool = False
    """The field is hidden from this user: neither answer is told."""
    had: Any = None
    """What it was, and `value`, what it is: people by name."""
    value: Any = None
    had_by_name: str | None
    by_name: str | None
    reason: str
    at: datetime
    rules: list[str] = []
    """The rules that read it, in words."""
    property: dict[str, Any] | None = None
    """The field's schema on its form, to draw both with."""
    type: str | None = None
    unit: str | None = None


def _rules(workflow: Mapping[str, Any], flow: str) -> dict[str, list[str]]:
    model = WorkflowV1.model_validate(upgrade(dict(workflow)), context={"draft": True})
    found = next((f for f in model.flows if f.key == flow), None)
    return rules_reading(model, found) if found else {}


def argued(view: "tasks.TaskView", rows: Iterable[Any], mine: Mapping[str, Any]) -> list[Any]:
    """Those of `rows` (each field's newest value) that `mine` replaces and somebody must say why.
    `rows` are of fields guarded against an unseen change already."""
    from zm_api.tasks import _BLANK

    opened = view.task.get("created")
    found = [
        r
        for r in rows
        if r.field in mine
        and r.field not in view.hidden  # they can't be told of it, so nor asked why
        and getattr(r, "by_user", None) is not None
        and r.by_user != view.me.id
        and not str(r.by_form or "").startswith(NOT_A_PERSON)
        and opened is not None
        and r.sent_at > time_of(opened) + SKEW
        and r.value != mine[r.field]
        and r.value not in _BLANK  # nothing of theirs is lost
    ]
    if not found:  # the release is only read for these
        return []
    read = _rules(view.release.workflow, view.case.flow)
    return [r for r in found if read.get(r.field)]


async def record(
    conn: AsyncConnection,
    case_id: UUID,
    submission_id: UUID,
    rows: Iterable[Any],
    mine: Mapping[str, Any],
    reason: str,
) -> None:
    """With the submission that replaces them, in its transaction."""
    statement = text(
        "insert into app.overwrite_reviews (case_id, submission_id, field, had, had_by, value,"
        " reason) values (:c, :s, :f, :had, :by, :v, :r)"
    ).bindparams(bindparam("had", type_=JSONB), bindparam("v", type_=JSONB))
    for r in rows:
        await conn.execute(
            statement,
            {"c": case_id, "s": submission_id, "f": r.field, "had": r.value, "by": r.by_user,
             "v": mine[r.field], "r": reason},
        )  # fmt: skip


async def tell(conn: AsyncConnection, submission_id: UUID, actor: UUID) -> None:
    """Once the engine took the step and its answers are saved: whoever's answer it replaced."""
    found = await conn.execute(
        text(
            "select r.id, r.case_id, r.field, r.had_by, s.task_def_key,"
            " v.workflow -> 'fields' -> r.field ->> 'label' as label from app.overwrite_reviews r"
            " join app.submissions s on s.id = r.submission_id"
            " join app.releases v on v.version = s.release_version"
            " where r.submission_id = :s"
        ),
        {"s": submission_id},
    )
    for r in found.all():
        await notifications.emit(
            conn,
            KIND,
            r.case_id,
            f"{KIND}:{r.id}",
            task_key=r.task_def_key,
            actor=actor,
            payload={"user": str(r.had_by), "field": r.label or r.field},
        )


_OPEN = (
    "select r.id, r.case_id, r.field, r.had, r.value, r.reason, r.at, c.code, c.flow_key as flow,"
    " c.process_instance_id as root, c.release_version as version, s.task_def_key as step,"
    " a.name as had_by_name, b.name as by_name from app.overwrite_reviews r"
    " join app.cases c on c.id = r.case_id join app.submissions s on s.id = r.submission_id"
    " left join app.users a on a.id = r.had_by left join app.users b on b.id = s.submitted_by"
    " where r.accepted_at is null and c.archived_at is null and s.status = 'committed'"
    " and not exists (select 1 from app.value_corrections x where x.case_id = r.case_id"
    " and x.field = r.field and x.at > r.at)"
    # a reopened case is another run: what its earlier one left open ended with that
    " and not exists (select 1 from app.case_instances x where x.case_id = r.case_id"
    " and x.ended_at > r.at)"
)


async def still_open(ctx: ClientContext, case_id: UUID | None = None) -> list[Any]:
    """The reviews nobody closed, oldest first, of cases that still run."""
    of_case = " and r.case_id = :c" if case_id is not None else ""
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(f"{_OPEN}{of_case} order by r.at, r.id"), {"c": case_id} if of_case else {}
            )
        ).all()
    if not rows:
        return []
    running = await ctx.operaton.process_instances(sorted({r.root for r in rows}))
    alive = {str(i["id"]) for i in running}
    return [r for r in rows if r.root in alive]


async def shown(
    ctx: ClientContext,
    rows: Iterable[Any],
    levels: Mapping[str, int],
    only: Collection[str] | None = None,
) -> list[tuple[Any, OverwriteOut]]:
    """`rows` as a user with these `levels` may read them, each beside its row. `only`: of these
    fields."""
    from zm_api import cases, field_history, tasks

    rows = [r for r in rows if only is None or r.field in only]
    if not rows:
        return []
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text("select version, workflow, forms from app.releases where version = any(:v)"),
            {"v": sorted({r.version for r in rows})},
        )
        releases = {x.version: x for x in found}
        starts = await cases._start_forms(conn, sorted(releases))
        hidden = {
            (v, flow): await field_history.hidden_for(
                conn, releases[v].workflow, starts.get((v, flow)), levels
            )
            for v, flow in {(r.version, r.flow) for r in rows}
        }
        people = {
            p
            for r in rows
            for v in (r.had, r.value)
            for p in tasks.person_ids(releases[r.version].workflow["fields"], {r.field: v})
        }
        names = await tasks.names_of(conn, people)
    rules = {(r.version, r.flow): _rules(releases[r.version].workflow, r.flow) for r in rows}
    out = []
    for r in rows:
        release = releases[r.version]
        defs = release.workflow["fields"]
        about = defs.get(r.field, {})
        secret = r.field in hidden[r.version, r.flow]

        def said(value: Any, field: str = r.field, defs: Any = defs) -> Any:
            return tasks.named(defs, {field: value}, names)[field]

        out.append(
            (
                r,
                OverwriteOut(
                    id=r.id,
                    field=r.field,
                    label=about.get("label", r.field),
                    hidden=secret,
                    had=None if secret else said(r.had),
                    value=None if secret else said(r.value),
                    had_by_name=r.had_by_name,
                    by_name=r.by_name,
                    # the reason may name the answer
                    reason="" if secret else r.reason,
                    at=r.at,
                    rules=rules[r.version, r.flow].get(r.field, []),
                    property=None
                    if secret
                    else cases.release_properties(release.forms).get(r.field),
                    type=about.get("type"),
                    unit=about.get("unit"),
                ),
            )
        )
    return out


async def accept(ctx: ClientContext, user: UUID, case_id: UUID, review: int) -> None:
    """Closes it, the answer standing. 404: another accepted it, or it is over."""
    async with ctx.db.begin() as conn:
        done = await conn.execute(
            text(
                "update app.overwrite_reviews set accepted_by = :u, accepted_at = now()"
                " where id = :i and case_id = :c and accepted_at is null returning id"
            ),
            {"u": user, "i": review, "c": case_id},
        )
        if done.scalar_one_or_none() is None:
            raise NotFound("Nobody has to look at this any more")
