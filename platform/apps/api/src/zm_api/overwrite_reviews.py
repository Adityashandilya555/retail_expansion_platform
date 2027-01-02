"""An answer one person replaced although another saved it while both had a step open (issue 644,
part B). The second person is shown both (issue 477); where a rule of the flow reads the field they
also say why. The case goes on with their answer, the first person is told, and the client's admins
see it under Needs attention, as does whoever may correct the field on the case's page.

It is **argued** (`argued`) only between two people whose steps were open together: the value there
came with a step a person sent after this one opened. A supervisor or a step that confirms it opens
later and changes it freely. Not for a `last_wins` field, one a for-each fills, nor one no rule
reads.

**Whatever saves a person's answers** goes through `check`, before it saves them, and `saved` of
what that returns, with them: a step's submission and a late approval (issue 844) alike.

A review is closed by accepting it; it is over as well once the field was corrected, or the case
ended or was archived, which is read from those and never written here. One of a step the engine
didn't take is never shown. A newer answer doesn't close it, or saving the field again would bury
it: it is shown with what the case says now, and that is what accepting it accepts."""

from collections import OrderedDict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import notifications
from zm_api.context import ClientContext
from zm_api.errors import Conflict, NotFound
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
    """What it was, and `value`, what replaced it: people by name."""
    value: Any = None
    changed: bool = False
    """The case says something else by now: `now`, saved by `now_by_name`."""
    now: Any = None
    now_by_name: str | None = None
    seen: int
    """Sent back to accept it: what the case said when this was read."""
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


_READ: OrderedDict[tuple[str, str], dict[str, list[str]]] = OrderedDict()
_READ_MAX = 256  # a release's flows, of every client, per API process


def _rules(sha256: str, workflow: Mapping[str, Any], flow: str) -> dict[str, list[str]]:
    """Field → the rules of the flow that read it. Kept by the release's hash: a published release
    never changes, and reading one takes tens of milliseconds in which nobody else is served."""
    found = _READ.get((sha256, flow))
    if found is None:
        model = WorkflowV1.model_validate(upgrade(dict(workflow)), context={"draft": True})
        its = next((f for f in model.flows if f.key == flow), None)
        found = _READ[sha256, flow] = rules_reading(model, its) if its else {}
        while len(_READ) > _READ_MAX:
            _READ.popitem(last=False)
    _READ.move_to_end((sha256, flow))
    return found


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
    read = _rules(view.release.sha256, view.release.workflow, view.case.flow)
    return [r for r in found if read.get(r.field)]


@dataclass(frozen=True)
class Replaced:
    """What one person's answers replace of others', and why: nothing, most of the time."""

    case_id: UUID
    rows: Sequence[Any]
    mine: Mapping[str, Any]
    reason: str | None

    async def saved(self, conn: AsyncConnection, submission_id: UUID) -> None:
        """With the submission that holds the answers, in its transaction. One the engine has yet to
        take tells nobody: `tell` does, once its answers are the case's."""
        if not self.rows:
            return
        statement = text(
            "insert into app.overwrite_reviews (case_id, submission_id, field, had, had_by, value,"
            " reason) values (:c, :s, :f, :had, :by, :v, :r)"
        ).bindparams(bindparam("had", type_=JSONB), bindparam("v", type_=JSONB))
        for r in self.rows:
            await conn.execute(
                statement,
                {"c": self.case_id, "s": submission_id, "f": r.field, "had": r.value,
                 "by": r.by_user, "v": self.mine[r.field], "r": self.reason},
            )  # fmt: skip
        await tell(conn, submission_id)


async def check(
    conn: AsyncConnection,
    view: "tasks.TaskView",
    values: Mapping[str, Any],
    seen: Mapping[str, int] | None,
    reason: str | None,
) -> Replaced:
    """Before `values` are saved, holding the case: 409 as `tasks.refuse_if_replacing`, or what to
    save with them. `seen` None: a caller that doesn't compare."""
    from zm_api import tasks

    rows: Sequence[Any] = ()
    if seen is not None:
        rows = await tasks.refuse_if_replacing(conn, view, values, seen, reason)
    return Replaced(view.case.id, rows, values, reason)


async def tell(conn: AsyncConnection, submission_id: UUID) -> None:
    """Whoever's answer the submission replaced, once its own are saved; nobody before that."""
    found = await conn.execute(
        text(
            "select r.id, r.case_id, r.field, r.had_by, s.task_def_key, s.submitted_by,"
            " v.workflow -> 'fields' -> r.field ->> 'label' as label from app.overwrite_reviews r"
            " join app.submissions s on s.id = r.submission_id"
            " join app.releases v on v.version = s.release_version"
            " where r.submission_id = :s and s.status = 'committed'"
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
            actor=r.submitted_by,
            payload={"user": str(r.had_by), "field": r.label or r.field},
        )


_NEWEST = (
    "select v.id, v.value, v.submission_id, v.correction_id, v.missing_details_id"
    " from app.case_values v where v.case_id = r.case_id and v.field = r.field"
    " order by v.at desc, v.id desc limit 1"
)


def _open() -> str:
    """The reviews nobody closed, of cases that still run, each with the field's value now."""
    from zm_api.lookups import CASE_STATUS_SQL, ENDING_SQL  # it reads tasks, which reads this

    return (
        "select r.id, r.case_id, r.field, r.had, r.value, r.reason, r.at, c.code,"
        " c.flow_key as flow, c.release_version as version, s.task_def_key as step,"
        " a.name as had_by_name, b.name as by_name, n.id as now_id, n.value as now,"
        " u.name as now_by_name from app.overwrite_reviews r"
        " join app.cases c on c.id = r.case_id join app.submissions s on s.id = r.submission_id"
        f" join lateral ({_NEWEST}) n on true"
        " left join app.users a on a.id = r.had_by left join app.users b on b.id = s.submitted_by"
        " left join app.submissions ns on ns.id = n.submission_id"
        " left join app.value_corrections nc on nc.id = n.correction_id"
        " left join app.missing_details nm on nm.id = n.missing_details_id"
        " left join app.users u on u.id = coalesce(ns.submitted_by, nc.by_user, nm.done_by)"
        f" {CASE_STATUS_SQL}"
        " where r.accepted_at is null and c.archived_at is null and s.status = 'committed'"
        # a case that was closed may run on for its clean-up, where nothing of it is decided
        f" and {ENDING_SQL} = 'open' and exists (select from operaton.act_ru_execution e"
        " where e.id_ = c.process_instance_id)"
        " and not exists (select 1 from app.value_corrections x where x.case_id = r.case_id"
        " and x.field = r.field and x.at > r.at)"
        # a reopened case is another run: what its earlier one left open ended with that
        " and not exists (select 1 from app.case_instances x where x.case_id = r.case_id"
        " and x.ended_at > r.at)"
    )


async def still_open(ctx: ClientContext, case_id: UUID | None = None) -> list[Any]:
    """The reviews nobody closed, oldest first, of cases that still run."""
    # shortcut: one left open when its case ended is skipped here each time; a worker's pass closes
    # those if they ever are many
    of_case = " and r.case_id = :c" if case_id is not None else ""
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text(f"{_open()}{of_case} order by r.at, r.id"), {"c": case_id} if of_case else {}
        )
        return list(found.all())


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
            text(
                "select version, workflow, forms, sha256 from app.releases where version = any(:v)"
            ),
            {"v": sorted({r.version for r in rows})},
        )
        releases = {x.version: x for x in found}
        starts = await cases._start_forms(conn, sorted(releases))
        hidden = {
            (v, flow): await field_history.hidden_for(
                conn, flow, starts.get((v, flow)), releases[v].workflow, levels
            )
            for v, flow in {(r.version, r.flow) for r in rows}
        }
        people = {
            p
            for r in rows
            for v in (r.had, r.value, r.now)
            for p in tasks.person_ids(releases[r.version].workflow["fields"], {r.field: v})
        }
        names = await tasks.names_of(conn, people)
    rules = {
        (v, flow): _rules(releases[v].sha256, releases[v].workflow, flow)
        for v, flow in {(r.version, r.flow) for r in rows}
    }
    out = []
    for r in rows:
        release = releases[r.version]
        defs = release.workflow["fields"]
        about = defs.get(r.field, {})
        secret = r.field in hidden[r.version, r.flow]
        newer = not secret and r.now != r.value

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
                    changed=newer,
                    now=said(r.now) if newer else None,
                    now_by_name=r.now_by_name if newer else None,
                    seen=r.now_id,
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


async def accept(ctx: ClientContext, user: UUID, case_id: UUID, review: int, seen: int) -> None:
    """Closes it, what the case says standing. 404: another accepted it, or it is over; 409: the
    value isn't the one they saw (`OverwriteOut.seen`)."""
    from zm_api import tasks

    async with ctx.db.begin() as conn:
        await tasks.hold_unarchived(conn, case_id)  # whoever saves a value of it waits, or has
        found = await conn.execute(
            text(
                f"select n.id from app.overwrite_reviews r join lateral ({_NEWEST}) n on true"
                " where r.id = :i and r.case_id = :c and r.accepted_at is null for update of r"
            ),
            {"i": review, "c": case_id},
        )
        now = found.scalar_one_or_none()
        if now is None:
            raise NotFound("Nobody has to look at this any more")
        if now != seen:
            raise Conflict("This changed just now. Look at it again")
        await conn.execute(
            text(
                "update app.overwrite_reviews set accepted_by = :u, accepted_at = now()"
                " where id = :i"
            ),
            {"u": user, "i": review},
        )
