"""How urgent a case is (issue 558), as its flow's `priority` says.

The level someone set by hand counts first (`app.cases.priority`), then the flow's rule table
looked up with the case's latest values, then the flow's fixed level. Only the first is stored: the
rest is worked out whenever a case is read, so a corrected value or a new release counts at once and
nothing has to follow the many ways a value is saved.
"""

import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, endings, notifications, start_rules, tasks
from zm_api.context import ClientContext
from zm_api.errors import Conflict, FieldError, Forbidden, NotFound, UnprocessableContent
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.models import PRIORITY_VALUES, PriorityLevel, RuleTable
from zm_schema.rules import look_up

SET = "priority_set"
"""The `app.events` kind of a level set by hand: `was` and `now` (levels), `by_rule` (it was given
back to the flow's rule) and `reason`. Nobody is notified of it."""


class PriorityIn(BaseModel):
    level: PriorityLevel | None
    """Null gives the case back to its flow's own rule."""
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    """Shown in the case's activity."""


class PriorityOut(BaseModel):
    code: str
    priority: PriorityLevel


# --- the level (pure) ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Rating:
    """A flow's `priority`, read once for many cases."""

    level: PriorityLevel
    table: RuleTable | None
    output: str
    types: Mapping[str, str]

    @property
    def reads(self) -> list[str]:
        """The fields its table looks at."""
        return self.table.inputs if self.table is not None else []

    def by_rule(self, values: Mapping[str, Any]) -> PriorityLevel:
        """What the flow says of a case with these values."""
        row = look_up(self.table, values, self.types) if self.table is not None else None
        return self.level if row is None else row[self.output]


def _setting(workflow: Mapping[str, Any], flow_key: str) -> Mapping[str, Any] | None:
    flow = next((f for f in workflow["flows"] if f["key"] == flow_key), {})
    return flow.get("priority")


def rating(workflow: Mapping[str, Any], flow_key: str) -> Rating | None:
    """None: the flow's cases have no priority."""
    setting = _setting(workflow, flow_key)
    if setting is None:
        return None
    ref = setting.get("table")
    table = RuleTable.model_validate(workflow["rules"][ref["rule"]]) if ref else None
    return Rating(
        setting.get("level", "normal"),
        table,
        ref["output"] if ref else "",
        {k: workflow["fields"][k]["type"] for k in (table.inputs if table else ())},
    )


def own_steps(workflow: Mapping[str, Any]) -> set[str]:
    """The steps that set a `priority` of their own: the engine has it, whatever the case's."""
    out: set[str] = set()
    for flow in tasks.flat_flows(workflow):
        steps = [t for s in flow["stages"] for t in tasks_in(stage_steps(s))]
        steps += [b["step"] for b in flow.get("broadcasts") or []]
        out |= {t["id"] for t in steps if t.get("priority")}
    return out


def may_set(
    workflow: Mapping[str, Any],
    flow_key: str,
    *,
    user_id: UUID,
    initiator: UUID | None,
    memberships: Mapping[str, int],
    roles: Collection[str],
) -> bool:
    who = (_setting(workflow, flow_key) or {}).get("set_by") or []
    return start_rules.admits(
        who, user_id=user_id, initiator=initiator, memberships=memberships, roles=roles
    )


# --- reading -------------------------------------------------------------------------------------


async def levels(
    conn: AsyncConnection,
    found: Collection[tasks.Case],
    workflows: Mapping[int, Mapping[str, Any]],
) -> dict[UUID, PriorityLevel]:
    """Each case's level now, by its id; none for a flow without `priority`. One query whatever the
    count, and none unless a flow has a table."""
    pairs = {(c.release_version, c.flow) for c in found if c.release_version in workflows}
    ratings = {(v, f): r for v, f in pairs if (r := rating(workflows[v], f)) is not None}
    rated = [(c, ratings[c.release_version, c.flow]) for c in found
             if (c.release_version, c.flow) in ratings]  # fmt: skip
    asked = {f for c, r in rated if c.priority is None for f in r.reads}
    looked = [c.id for c, r in rated if c.priority is None and r.reads]
    values = await cases._latest_values(conn, looked, asked) if looked else {}
    return {c.id: c.priority or r.by_rule(values.get(c.id, {})) for c, r in rated}


async def history(
    conn: AsyncConnection, case: tasks.Case, workflow: Mapping[str, Any]
) -> list[cases.Event]:
    """Every change of the case's level: those by hand as they were recorded, and those its table
    made, told from the values it read as they were saved. Those by hand stay when the case's
    release has no `priority` any more."""
    rated = rating(workflow, case.flow)
    by_hand = (
        await conn.execute(
            text(
                "select e.at, e.actor, e.payload, u.name from app.events e"
                " left join app.users u on u.id = e.actor"
                " where e.case_id = :c and e.kind = :k order by e.at, e.id"
            ),
            {"c": case.id, "k": SET},
        )
    ).all()
    saved: Iterable[Any] = ()
    if rated is not None and rated.reads:
        saved = (
            await conn.execute(
                text(
                    "select field, value, at from app.case_values"
                    " where case_id = :c and field = any(:f) order by at, id"
                ),
                {"c": case.id, "f": rated.reads},
            )
        ).all()
    # ponytail: read with the table of the case's release now, so after a move to a release with
    # another table the past reads by that one; record the table's changes too if it matters
    out = [
        cases.Event(
            "priority",
            e.at,
            by=e.actor,
            by_name=e.name,
            old=e.payload["was"],
            new=e.payload["now"],
            action="by_rule" if e.payload["by_rule"] else None,
            reason=e.payload["reason"],
        )
        for e in by_hand
    ]
    if rated is None:
        return out
    values: dict[str, Any] = {}
    was = rated.level
    for at, rows in groupby(saved, key=lambda r: r.at):  # one save writes its fields at once
        values |= {r.field: r.value for r in rows}
        now = rated.by_rule(values)
        standing = next((e for e in reversed(by_hand) if e.at <= at), None)
        if now != was and (standing is None or standing.payload["by_rule"]):
            out.append(cases.Event("priority", at, old=was, new=now))
        was = now
    return out


# --- setting it ----------------------------------------------------------------------------------


async def set_level(ctx: ClientContext, user_id: UUID, code: str, body: PriorityIn) -> PriorityOut:
    """Set the case's level, or give it back to its flow's rule: 404 outside the user's scope
    (before any 403), 403 unless the flow's `priority.set_by` admits them, 409 when the case has
    ended or is archived, 422 when nothing would change."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        me = await tasks.person(conn, user_id)
    if not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, [case.release_version])
        initiator = (
            await conn.execute(
                text("select created_by from app.cases where id = :c"), {"c": case.id}
            )
        ).scalar_one()

    def refuse(workflow: Mapping[str, Any], flow_key: str) -> None:
        if not may_set(
            workflow,
            flow_key,
            user_id=user_id,
            initiator=initiator,
            memberships=me.levels,
            roles=me.roles,
        ):
            raise Forbidden("You can't set this case's priority")

    refuse(workflows[case.release_version], case.flow)
    if await cases.status_of(ctx, case) != "open":
        raise Conflict("The case has already ended")
    async with ctx.db.begin() as conn:
        # a close and another person setting it wait for this one, or this for them
        await tasks.hold_unarchived(conn, (await endings.locked(conn, code)).id)
        case = (await tasks._cases_by_code(conn, [code]))[code]
        if await cases.status_of(ctx, case) != "open":  # it may have closed meanwhile
            raise Conflict("The case has already ended")
        workflows = await tasks._workflows(conn, [case.release_version])
        refuse(workflows[case.release_version], case.flow)  # it may have moved to another release
        if body.level == case.priority:
            raise UnprocessableContent(
                "No change", errors=[FieldError(path="/level", message="No change")]
            )
        was = (await levels(conn, [case], workflows))[case.id]
        await conn.execute(
            text("update app.cases set priority = :p where id = :c"),
            {"p": body.level, "c": case.id},
        )
        now = (await levels(conn, [replace(case, priority=body.level)], workflows))[case.id]
        await notifications.emit(
            conn,
            SET,
            case.id,
            f"{SET}:{uuid.uuid4()}",
            actor=user_id,
            payload={
                "was": was,
                "now": now,
                "by_rule": body.level is None,
                "reason": body.reason,
            },
        )
    return PriorityOut(code=case.code, priority=now)


def for_step(level: PriorityLevel | None, own: int, *, sets_own: bool) -> int:
    """An open step's priority: its `own` (the engine's) when it sets one, else its case's."""
    return own if level is None or sets_own else PRIORITY_VALUES[level]
