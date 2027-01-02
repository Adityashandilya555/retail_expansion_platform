"""Start rules (issue 394): who may start work out of the normal order on one case, and when.

A flow's `start_rules` are a configurable access policy. A rule opens either an on-demand step (a
broadcast's step, on this case only) or a stage before the stages in its `after` have ended (its
compiled gate, `zm_compiler.start_message`). `offers` is the one evaluator: the case page lists
what it returns, and `start` refuses whatever it wouldn't offer, so the two can't disagree.
"""

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import text

from zm_api import cases, handovers, tasks
from zm_api.context import ClientContext
from zm_api.errors import Conflict, Forbidden, NotFound
from zm_compiler import process_key, start_message
from zm_schema.conditions import evaluate, today_in
from zm_schema.locale import timezone_of
from zm_schema.models import Condition
from zm_schema.semantics import broadcast_message

_log = logging.getLogger("zm_api.start_rules")

RUNNING = "open"
"""A stage's state while it runs (`cases.StageState`)."""
UNSTARTED = "queued"
"""A stage's state before it has started."""


@dataclass(frozen=True)
class Offer:
    rule: str
    label: str
    opens: Literal["step", "stage"]
    stages: tuple[str, ...]
    """Where it opens: a step's running stages (the first, or each per `where`); a stage's own
    key."""


class OfferOut(BaseModel):
    """A start rule the user may use on the case now (issue 394)."""

    rule: str
    label: str
    opens: Literal["step", "stage"]
    stages: list[str]
    """Where it opens: the stages a step opens in, or the stage itself."""

    @classmethod
    def of(cls, o: Offer) -> "OfferOut":
        return cls(rule=o.rule, label=o.label, opens=o.opens, stages=list(o.stages))


def admits(
    who: Collection[Mapping[str, Any]],
    *,
    user_id: UUID,
    initiator: UUID | None,
    memberships: Mapping[str, int],
    roles: Collection[str],
) -> bool:
    """Some entry admits the user: the case's initiator, a role's holder, or a member of the
    department at the entry's level or above (as a case control's `who`, issue 220)."""
    for e in who:
        if e.get("initiator"):
            if initiator == user_id:
                return True
        elif "role" in e:
            if e["role"] in roles:
                return True
        elif memberships.get(e["department"], 0) >= e["level"]:
            return True
    return False


@dataclass(frozen=True)
class CaseState:
    """What the rules read of one case."""

    status: str
    on_hold: bool
    stages: Mapping[str, str]
    """Stage key → its state (`cases.StageState`), in the flow's order."""
    values: Mapping[str, Any]
    open_steps: Collection[str]
    """The task definition keys open on the case, once per open task."""


def holds(rule: Mapping[str, Any], workflow: Mapping[str, Any], values: Mapping[str, Any]) -> bool:
    when = rule.get("when")
    if when is None:
        return True
    types = {k: f.get("type", "text") for k, f in (workflow.get("fields") or {}).items()}
    try:
        return evaluate(
            TypeAdapter(Condition).validate_python(when),
            values,
            types,
            today=today_in(timezone_of(workflow)),
        )
    except (ValueError, TypeError):  # a rule the release can't read offers nothing
        _log.warning("start rule %s: its `when` can't be evaluated", rule.get("key"))
        return False


def _why_not(
    rule: Mapping[str, Any],
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    case: CaseState,
) -> str | tuple[str, ...]:
    """Where the rule opens on this case now, or why it can't (a 409's detail)."""
    if case.status != "open":
        return "The case isn't open"
    if case.on_hold:
        return "The case is on hold"
    if not holds(rule, workflow, case.values):
        return "The rule's condition doesn't hold on this case"
    pending = rule.get("while_pending") or []
    # an approval chain's steps are `<task>__appr_<dept>_L<n>` (issue 218): the task's own
    if pending and not any(
        k == t or k.startswith(f"{t}__") for k in case.open_steps for t in pending
    ):
        return "None of the steps it waits on is pending"
    opens = rule["opens"]
    if "stage" in opens:
        if case.stages.get(opens["stage"]) != UNSTARTED:
            return "That stage has already started"
        return (opens["stage"],)
    broadcast = next((b for b in flow.get("broadcasts") or [] if b["key"] == opens["step"]), None)
    if broadcast is None:
        return "The case's release has no such step"
    running = tuple(
        s for s in case.stages if s in broadcast["stages"] and case.stages[s] == RUNNING
    )
    if not running:
        return "None of the step's stages is running"
    open_now = sum(1 for t in case.open_steps if t == broadcast["step"]["id"])
    if open_now >= (rule.get("max_open") or 1):
        return "That step is already open on this case"
    return running if rule.get("where") == "each" else running[:1]


def offers(
    workflow: Mapping[str, Any],
    flow_key: str,
    case: CaseState,
    *,
    user_id: UUID,
    initiator: UUID | None,
    memberships: Mapping[str, int],
    roles: Collection[str],
    admin: bool,
) -> list[Offer]:
    """The rules the user may use on the case now, each with where it opens."""
    flow = tasks._flow(workflow, flow_key) or {}
    out: list[Offer] = []
    for rule in flow.get("start_rules") or []:
        if not _admitted(rule, user_id, initiator, memberships, roles, admin):
            continue
        where = _why_not(rule, workflow, flow, case)
        if isinstance(where, tuple):
            kind: Literal["step", "stage"] = "stage" if "stage" in rule["opens"] else "step"
            out.append(Offer(rule["key"], rule["label"], kind, where))
    return out


def _admitted(
    rule: Mapping[str, Any],
    user_id: UUID,
    initiator: UUID | None,
    memberships: Mapping[str, int],
    roles: Collection[str],
    admin: bool,
) -> bool:
    if admin and rule.get("admins", True):
        return True
    return admits(
        rule.get("who") or [],
        user_id=user_id,
        initiator=initiator,
        memberships=memberships,
        roles=roles,
    )


async def available(ctx: ClientContext, user_id: UUID, code: str) -> list[OfferOut]:
    """The start rules the user may use on case `code` now; 404 outside their scope."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        me = await tasks.person(conn, user_id)
    if not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    if case.archived_at is not None:
        return []
    async with ctx.db.connect() as conn:
        workflow, initiator, admin = await _case_row(conn, case.id, user_id)
    if not (tasks._flow(workflow, case.flow) or {}).get("start_rules"):
        return []
    state = await case_state(ctx, workflow, case)
    found = offers(
        workflow,
        case.flow,
        state,
        user_id=user_id,
        initiator=initiator,
        memberships=me.levels,
        roles=me.roles,
        admin=bool(admin),
    )
    return [OfferOut.of(o) for o in found]


async def _case_row(conn: Any, case_id: UUID, user_id: UUID) -> tuple[Any, UUID | None, bool]:
    """The case's release workflow, its initiator, and whether the user is the client admin."""
    found = (
        await conn.execute(
            text(
                "select r.workflow, c.created_by, u.is_client_admin from app.cases c"
                " join app.releases r on r.version = c.release_version"
                " left join app.users u on u.id = :u where c.id = :c"
            ),
            {"c": case_id, "u": user_id},
        )
    ).one()
    return found[0], found[1], bool(found[2])


# --- starting one --------------------------------------------------------------------------------


async def start(ctx: ClientContext, user_id: UUID, code: str, key: str) -> OfferOut:
    """Use rule `key` on case `code`: 404 when the user can't see the case or its release has no
    such rule, 403 when the rule doesn't admit them, 409 when it can't open now (or the engine
    took nothing: a stage that started meanwhile). Starts of one rule on one case run one at a
    time (a transaction lock), so two at once can't exceed `max_open`. Each opening is recorded
    in the case's activity (`app.case_broadcasts`, the rule's key and label)."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        me = await tasks.person(conn, user_id)
    if not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    async with ctx.db.begin() as conn:
        workflow, initiator, admin = await _case_row(conn, case.id, user_id)
        flow = tasks._flow(workflow, case.flow) or {}
        rule = next((r for r in flow.get("start_rules") or [] if r["key"] == key), None)
        if rule is None:
            raise NotFound("No such start rule for this case")
        if not _admitted(rule, user_id, initiator, me.levels, me.roles, admin):
            raise Forbidden("You can't start this on the case")
        tasks.refuse_archived(case)
        # one start at a time per case and rule: the check below and the correlation agree
        await conn.execute(
            text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{code}:{key}"}
        )
        state = await case_state(handovers.reading(ctx, conn), workflow, case)
        where = _why_not(rule, workflow, flow, state)
        if not isinstance(where, tuple):
            raise Conflict(where)
        opened: list[str] = []
        for stage in where:
            if "stage" in rule["opens"]:
                message = start_message(process_key(ctx.client.slug, case.flow), stage)
            else:
                message = broadcast_message(case.flow, rule["opens"]["step"], stage)
            if await ctx.operaton.correlate_all(message, case.code, {}):
                opened.append(stage)
        if not opened:
            raise Conflict("Nothing on the case took it: it has moved on meanwhile")
        for stage in opened:
            await conn.execute(
                text(
                    "insert into app.case_broadcasts (case_id, broadcast, label, stage, by_user,"
                    " by_kind) values (:c, :b, :l, :s, :u, 'client')"
                ),
                {"c": case.id, "b": key, "l": rule["label"], "s": stage, "u": user_id},
            )
    kind: Literal["step", "stage"] = "stage" if "stage" in rule["opens"] else "step"
    return OfferOut(rule=key, label=rule["label"], opens=kind, stages=opened)


async def case_state(
    ctx: ClientContext, workflow: Mapping[str, Any], case: tasks.Case
) -> CaseState:
    """The case as the rules read it: its status and stages from the main instance's history,
    its latest value of each field (the start form's and every step's), and its open steps."""
    flow = tasks._flow(workflow, case.flow) or {}
    marks = [f"{p}{s['key']}{x}" for s in flow.get("stages", []) for p, x in cases.STAGE_MARKS]
    found = await ctx.operaton.history_variables(
        [case.process_instance_id], ["case_status", cases.ON_HOLD, *marks]
    )
    variables = cases._by_instance(found).get(case.process_instance_id, {})
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select field, value from app.case_values where case_id = :c order by id"),
            {"c": case.id},
        )
        values = {r.field: r.value for r in rows}
    open_steps = [
        str(t.get("taskDefinitionKey", ""))
        for t in await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    ]
    return CaseState(
        status=cases.case_status(variables),
        on_hold=cases._held(variables),
        stages={s.key: s.state for s in cases.stage_states(flow.get("stages", []), variables)},
        values=values,
        open_steps=open_steps,
    )
