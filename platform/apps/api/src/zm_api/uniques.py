"""Unique fields (issue 481): no two cases may hold the same value of a flow's `unique` rule.

Each case's value of each rule is one row of `app.unique_values` (0051), as a fingerprint
(`zm_schema.uniques`). The live release's rules bind every case, whichever release it runs on.

- `claim` runs before the engine is told anything, in the transaction that records the write: it
  refuses a value another case holds (`Taken`) and reserves the new one. While steps of one case
  wait for the engine, any of them may still fail or finish first, so every value the case could
  end up with is reserved (`_reachable`); what can't happen any more goes (`settle`, `release`).
- `settle` runs where the values are written (`app.case_values`), in the same transaction: the
  case then holds exactly what its latest values say, and its old value is free. A value written
  past `claim` that clashes anyway is flagged, never lost: the engine has already moved.
- A start has no case yet, so `guard` checks and holds the value's lock until the case, with its
  row, is committed.

Two requests for one value run one after the other (an advisory lock on the value); the table's
unique index is the backstop. Publishing a rule takes `RULES` exclusively while it reads every
case's values, so a write either comes before it (and is read) or after it (and sees the rule).

A holder whose state the rule doesn't count (`counts`) is found when someone else wants its value:
nothing has to watch cases close. Its row goes then; if it is reopened, `repair` checks again.

`RULES` is never taken on a second connection while a first has it (`settle(locked=True)`): a
publish waiting between the two would stop both for good.
"""

import hashlib
import json
import logging
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Path, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import locks, releases
from zm_api.context import (
    ClientContext,
    ClientCtx,
    OwnerCtx,
    UserId,
    client_router,
    owner_router,
)
from zm_api.drafts import OwnedClient, _draft
from zm_api.errors import (
    BadRequest,
    Conflict,
    FieldError,
    NotFound,
    TooManyRequests,
    UnprocessableContent,
)
from zm_schema.uniques import Rule, fingerprint, rules_for, rules_of

_log = logging.getLogger(__name__)

RULES = "zm_unique_rules"
"""The advisory lock between a write's checks (shared) and a publish that changes the rules."""


@dataclass(frozen=True)
class Holder:
    case_id: UUID
    code: str


@dataclass(frozen=True)
class Clash:
    rule: Rule
    holder: Holder


class Taken(Exception):
    """Another case holds the value of a rule that refuses clashes."""

    def __init__(self, clashes: list[Clash]) -> None:
        super().__init__("taken")
        self.clashes = clashes


class UniqueRefused(UnprocessableContent):
    """`Taken`, said to a person: the message on each of the rule's fields they sent."""


# --- the rules -----------------------------------------------------------------------------------


_LIVE = (
    "jsonb_build_object('flows', r.workflow->'flows', 'fields', r.workflow->'fields') as workflow"
)


async def live(conn: AsyncConnection, case_id: UUID, *, lock: bool = True) -> list[Rule]:
    """The live release's rules that bind the case. Read under `RULES`: a publish that adds a rule
    has either read this case's values already, or waits for this transaction."""
    if lock:
        await _rules_lock(conn)
    found = (
        await conn.execute(
            text(
                f"select c.flow_key, {_LIVE} from app.releases r, app.cases c"
                " where r.active and c.id = :c"
            ),
            {"c": case_id},
        )
    ).one_or_none()
    return rules_for(found.workflow, found.flow_key) if found else []


async def live_for(conn: AsyncConnection, flow: str) -> list[Rule]:
    """The same for a case of `flow` about to start, whose `guard` has `RULES`."""
    workflow = (
        await conn.execute(text(f"select {_LIVE} from app.releases r where r.active"))
    ).scalar_one_or_none()
    return rules_for(workflow, flow) if workflow else []


async def _hold_case(conn: AsyncConnection, case_id: UUID) -> None:
    """Two steps of one case that fill an address and its city at once go one by one, so one of
    them sees both."""
    await conn.execute(
        text("select 1 from app.cases where id = :c for no key update"), {"c": case_id}
    )


def fields_of(rules: Iterable[Rule], shown: Collection[str]) -> list[str]:
    """The fields of `shown` some rule reads: the form checks them as the person leaves them."""
    return sorted({f for r in rules for f in r.fields if f in shown})


def marked(form: Mapping[str, Any], rules: Iterable[Rule]) -> dict[str, Any]:
    """The form as served, its schema naming the fields to check (`x-zm-unique`)."""
    names = fields_of(rules, (form["schema"] or {}).get("properties", {}))
    if not names:
        return dict(form)
    return {**form, "schema": {**form["schema"], "x-zm-unique": names}}


# --- reads ---------------------------------------------------------------------------------------


async def _current(conn: AsyncConnection, case_id: UUID | None) -> dict[str, Any]:
    """The case's latest saved values."""
    if case_id is None:
        return {}
    rows = await conn.execute(
        text(
            "select distinct on (field) field, value from app.case_values"
            " where case_id = :c order by field, at desc, id desc"
        ),
        {"c": case_id},
    )
    return {r.field: r.value for r in rows}


HANDED_ON = "the step was handed on; its answers are kept as a draft"
"""Why a submission failed whose step was handed on (`handovers`), or whose sender has it back
(`tasks._give_back`), until it is known that the engine didn't take it after all."""
_WAITING = (
    f"(status in ('pending', 'completed') or (status = 'failed' and last_error = '{HANDED_ON}'))"
)
"""A submission the engine is still taking: its values are not the case's yet, and may never be."""


Waiting = tuple[str, Mapping[str, Any]]
"""One of them: its engine task and its values."""
Part = tuple[tuple[str, str], ...]
"""What one says of a rule's fields: each field and its value as JSON."""


async def _waiting(conn: AsyncConnection, case_id: UUID | None) -> list[Waiting]:
    """The case's submissions the engine is still taking."""
    if case_id is None:
        return []
    rows = await conn.execute(
        text(
            f'select operaton_task_id as task, "values" as v from app.submissions'
            f" where case_id = :c and {_WAITING} order by created_at, id"
        ),
        {"c": case_id},
    )
    return [(r.task, r.v) for r in rows]


def _reachable(rule: Rule, saved: Mapping[str, Any], waiting: Iterable[Waiting]) -> list[str]:
    """Every value of the rule the case may end up with, the present one first: each waiting
    submission is saved whole or not at all, in any order, and at most one of a task's (each
    hand-over may leave one more, issue 506). Worked out from the last one saved backwards: one
    before it matters only for the fields it adds, so tasks that would add the same are one choice,
    and what is left to choose from is looked at once for each outcome so far."""
    # ponytail: many steps that each fill one field of the rule differently multiply; a case has
    # a few steps open. Reserve field by field if one ever has dozens.
    tries: dict[str, set[Part]] = {}
    for task, values in waiting:
        part = tuple(sorted((f, json.dumps(values[f])) for f in rule.fields if f in values))
        tries.setdefault(task, set()).add(part)
    todo: list[tuple[Part, list[set[Part]]]] = [((), list(tries.values()))]
    seen, found = set(), dict[str, None]()
    while todo:
        later, tasks = todo.pop()
        have = {f for f, _ in later}
        adds = ({tuple(x for x in part if x[0] not in have) for part in t} - {()} for t in tasks)
        left = sorted(sorted(t) for t in adds if t)
        if (state := (later, json.dumps(left))) in seen:
            continue
        seen.add(state)
        value = fingerprint(rule, {**saved, **{f: json.loads(v) for f, v in later}})
        if value is not None:
            found[value] = None
        for n, task in enumerate(left):
            if n == 0 or task != left[n - 1]:
                rest = [set(t) for t in left[:n] + left[n + 1 :]]
                todo += [(tuple(sorted(later + part)), rest) for part in task]
    return list(found)


def _counts(rule: Rule, row: Any) -> bool:
    """Whether a case still holds its value: as it stood when it was archived (issue 555), and only
    if the rule counts archived cases, so archiving a case never takes a value. One being deleted
    for good (issue 556) holds what it has left (`keep_counted`) until its row goes: the history
    that says how it stood goes before."""
    return row.deleting_at is not None or (
        row.state in rule.counts and (row.archived_at is None or "archived" in rule.counts)
    )


async def keep_counted(conn: AsyncConnection, case_id: UUID) -> None:
    """An archived case is about to be deleted for good: the values it doesn't hold any more go now,
    while its history can still tell."""
    state = await ending(conn, case_id)
    rules = await live(conn, case_id)
    gone = [r.id for r in rules if not {state, "archived"} <= r.counts]
    await conn.execute(
        text("delete from app.unique_values where case_id = :c and rule = any(:r)"),
        {"c": case_id, "r": gone},
    )


def _binds(rule: Rule, state: str | None) -> bool:
    return state is None or state in rule.counts


async def ending(conn: AsyncConnection, case_id: UUID) -> str:
    """How the case stands (`lookups.ENDING_SQL`), archived or not."""
    from zm_api.lookups import CASE_STATUS_SQL, ENDING_SQL

    found = await conn.execute(
        text(f"select {ENDING_SQL} from app.cases c {CASE_STATUS_SQL} where c.id = :c"),
        {"c": case_id},
    )
    return str(found.scalar_one())


async def _others(
    conn: AsyncConnection, rule: Rule, value: str, case_id: UUID | None, *, drop: bool = False
) -> list[Holder]:
    """The other cases that hold the value and count, the first holder first. `drop`: the rows of
    those that don't count go, so the value can be reserved."""
    from zm_api.lookups import CASE_STATUS_SQL, ENDING_SQL  # it reads tasks, which reads this

    rows = (
        await conn.execute(
            text(
                f"select u.id, u.case_id, c.code, {ENDING_SQL} as state, c.archived_at,"
                " c.deleting_at"
                " from app.unique_values u"
                f" join app.cases c on c.id = u.case_id {CASE_STATUS_SQL}"
                " where u.rule = :r and u.fingerprint = :f"
                " and (cast(:c as uuid) is null or u.case_id <> :c) order by u.clash, u.id"
            ),
            {"r": rule.id, "f": value, "c": case_id},
        )
    ).all()
    gone = [r.id for r in rows if not _counts(rule, r)]
    if drop and gone:
        await conn.execute(
            text("delete from app.unique_values where id = any(:ids)"), {"ids": gone}
        )
    return [Holder(r.case_id, r.code) for r in rows if _counts(rule, r)]


async def holders(conn: AsyncConnection, rule: Rule, values: Collection[str]) -> dict[str, str]:
    """The code of the first counted case that holds each of `values` (a sheet's, in one query)."""
    from zm_api.lookups import CASE_STATUS_SQL, ENDING_SQL

    if not values:
        return {}
    rows = await conn.execute(
        text(
            f"select u.fingerprint, c.code, {ENDING_SQL} as state, c.archived_at, c.deleting_at"
            " from app.unique_values u"
            f" join app.cases c on c.id = u.case_id {CASE_STATUS_SQL}"
            " where u.rule = :r and u.fingerprint = any(:f) order by u.clash desc, u.id desc"
        ),
        {"r": rule.id, "f": sorted(values)},
    )
    return {r.fingerprint: r.code for r in rows if _counts(rule, r)}


async def every_holder(conn: AsyncConnection, rule: Rule, value: str) -> list[str]:
    """The code of each counted case that holds `value`. A rule that refuses a clash may still find
    several: the owner kept them at Publish, or the rule only warned when they were saved."""
    return sorted({h.code for h in await _others(conn, rule, value, None)})


async def recheck(conn: AsyncConnection, case_id: UUID, state: str | None = None) -> None:
    """A closed case is about to be reopened, or an archived one restored to `state`: `Taken` when
    another took one of its values meanwhile (a rule that doesn't count such cases). Only checks,
    holding the values' locks: the reopening writes the case's row on a connection of its own.
    `settle` once it has."""
    current = await _current(conn, case_id)
    clashes = []
    for rule in await live(conn, case_id):
        value = fingerprint(rule, current)
        if value is None or not _binds(rule, state):
            continue
        await _lock(conn, rule, value)
        others = await _others(conn, rule, value, case_id)
        if others and rule.on_clash == "refuse" and not await _holds(conn, rule, value, case_id):
            clashes.append(Clash(rule, others[0]))
    if clashes:
        raise Taken(clashes)


def _wanted(
    rules: Iterable[Rule],
    saved: Mapping[str, Any],
    waiting: Iterable[Waiting],
    values: Mapping[str, Any],
) -> list[tuple[Rule, str]]:
    """Each rule `values` touches, with every value the case may then hold. In one order, so two
    writers take their locks in the same order."""
    out = []
    for rule in rules:
        if any(f in values for f in rule.fields):
            out += [(rule, v) for v in _reachable(rule, saved, waiting)]
    return sorted(out, key=lambda x: (x[0].id, x[1]))


async def _lock(conn: AsyncConnection, rule: Rule, value: str) -> None:
    await conn.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": _value_key(rule, value)},
    )


def _value_key(rule: Rule, value: str) -> str:
    return f"zm_unique:{rule.id}:{value}"


async def _rules_lock(conn: AsyncConnection, *, exclusive: bool = False) -> None:
    kind = "" if exclusive else "_shared"
    await conn.execute(
        text(f"select pg_advisory_xact_lock{kind}(hashtextextended(:k, 0))"), {"k": RULES}
    )


# --- writes --------------------------------------------------------------------------------------


async def _put(conn: AsyncConnection, rule: Rule, value: str, case_id: UUID, clash: bool) -> None:
    await conn.execute(
        text(
            "insert into app.unique_values (rule, fingerprint, case_id, clash)"
            " values (:r, :f, :c, :x)"
        ),
        {"r": rule.id, "f": value, "c": case_id, "x": clash},
    )


async def claim(
    conn: AsyncConnection, case_id: UUID, values: Mapping[str, Any], *, waits: bool = False
) -> None:
    """Reserve what `values` could make the case hold; `Taken` when a rule refuses it. Runs in the
    caller's transaction. `waits`: they are a submission's, already recorded there, that the
    engine is yet to take; else they are saved in this transaction."""
    rules = await live(conn, case_id)
    if not any(f in values for r in rules for f in r.fields):
        return
    await _hold_case(conn, case_id)
    saved = await _current(conn, case_id)
    if not waits:
        saved |= values
    clashes = []
    for rule, value in _wanted(rules, saved, await _waiting(conn, case_id), values):
        if await _holds(conn, rule, value, case_id):
            continue  # already its own: writing the same value again never clashes anew
        await _lock(conn, rule, value)
        others = await _others(conn, rule, value, case_id, drop=True)
        if others and rule.on_clash == "refuse":
            clashes.append(Clash(rule, others[0]))
        else:
            await _put(conn, rule, value, case_id, bool(others))
    if clashes:
        raise Taken(list({(c.rule.id, c.holder.case_id): c for c in clashes}.values()))


async def _holds(conn: AsyncConnection, rule: Rule, value: str, case_id: UUID) -> bool:
    return (
        await conn.execute(
            text(
                "select exists (select 1 from app.unique_values where rule = :r"
                " and fingerprint = :f and case_id = :c)"
            ),
            {"r": rule.id, "f": value, "c": case_id},
        )
    ).scalar_one()


async def settle(
    conn: AsyncConnection, case_id: UUID, *, locked: bool = False, state: str | None = None
) -> None:
    """After the case's values are written (or a submission's fate is known), in the same
    transaction: it holds what they say now, what waiting submissions may still make of them, and
    nothing older. `locked`: `RULES` and the values' locks are held already (`guard`).
    `state`: a case restored from the archive (issue 555) takes back only what counts in it."""
    rules = [r for r in await live(conn, case_id, lock=not locked) if _binds(r, state)]
    if not rules:
        return
    await _hold_case(conn, case_id)
    saved, waiting = await _current(conn, case_id), await _waiting(conn, case_id)
    reserved = await _reserving(conn, case_id)
    mine = (
        await conn.execute(
            text("select id, rule, fingerprint from app.unique_values where case_id = :c"),
            {"c": case_id},
        )
    ).all()
    for rule in rules:
        possible = _reachable(rule, saved, waiting)
        held = [m for m in mine if m.rule == rule.id]
        old = [m.id for m in held if m.fingerprint not in possible]
        old = [] if reserved else old  # one of them may be a value that isn't saved yet
        if old:
            await conn.execute(
                text("delete from app.unique_values where id = any(:ids)"), {"ids": old}
            )
        value = fingerprint(rule, saved)
        if value is None or any(m.fingerprint == value for m in held):
            continue
        if not locked:
            await _lock(conn, rule, value)
        others = await _others(conn, rule, value, case_id, drop=True)
        await _put(conn, rule, value, case_id, bool(others))


@asynccontextmanager
async def reserving(held: AsyncConnection, case_id: UUID) -> AsyncIterator[None]:
    """Around a `claim` whose values are saved in a later transaction, once the engine has them (a
    correction, a missing detail): until then no other `settle` of the case frees what it reserved.
    What nobody freed meanwhile, and what wasn't saved after an error, is freed on leaving. A
    session lock of `held`, so one that dies keeps nothing. No transaction of `held` may be open."""
    key = {"k": _RESERVING + str(case_id)}
    await held.execute(text("select pg_advisory_lock(hashtextextended(:k, 0))"), key)
    await held.commit()  # the lock outlives it
    try:
        yield
    finally:
        await held.rollback()
        await held.execute(text("select pg_advisory_unlock(hashtextextended(:k, 0))"), key)
        await held.commit()
        try:
            async with held.begin():
                await settle(held, case_id)
        except Exception:  # what was done stands
            _log.exception("couldn't free the values reserved")


_RESERVING = "zm_reserving:"


async def _reserving(conn: AsyncConnection, case_id: UUID) -> bool:
    """Whether another connection is `reserving` for the case, whose row this one holds."""
    free = await conn.execute(
        text("select pg_try_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": _RESERVING + str(case_id)},
    )
    return not free.scalar_one()


async def release(conn: AsyncConnection, submission: UUID) -> None:
    """The submission has just been marked failed: what only it could bring about is free again,
    and an acceptance it carried goes."""
    await conn.execute(
        text(
            "update app.unique_values set accepted_by = null, accepted_reason = null,"
            " accepted_at = null, accepted_submission = null where accepted_submission = :s"
        ),
        {"s": submission},
    )
    case_id = (
        await conn.execute(
            text("select case_id from app.submissions where id = :s"), {"s": submission}
        )
    ).scalar_one_or_none()
    if case_id is not None:
        await settle(conn, case_id)


@asynccontextmanager
async def guard(
    ctx: ClientContext,
    held: AsyncConnection,
    flow: str,
    values: Mapping[str, Any],
    user_id: UUID | None,
) -> AsyncIterator[None]:
    """Around starting a case of `flow`: its values are free, and stay so until the block has
    committed the case with its rows (`settle(locked=True)`). No rule is added meanwhile either.
    The locks are `held`'s, which `ctx` is `handovers.on`. `locks.InUse`, and none of them kept,
    while another start or write has one of the values, or a publish the rules."""
    taken: list[locks.Lock] = []

    async def take(lock: locks.Lock) -> None:
        if not await locks.take(held, lock):
            raise locks.InUse
        taken.append(lock)

    try:
        async with said(ctx, user_id, values), ctx.db.connect() as conn:
            await take(locks.Lock(RULES, shared=True, extended=True))
            clashes = []
            for rule, value in _wanted(await live_for(conn, flow), values, (), values):
                await take(locks.Lock(_value_key(rule, value), extended=True))
                others = await _others(conn, rule, value, None)
                if others and rule.on_clash == "refuse":
                    clashes.append(Clash(rule, others[0]))
            if clashes:
                raise Taken(clashes)
        yield
    finally:
        await locks.give_back(held, *taken)


# --- what people read ----------------------------------------------------------------------------


async def _seen(ctx: ClientContext, user_id: UUID | None, codes: Iterable[str]) -> set[str]:
    """Which of the cases the user may see; all of them for the system (`user_id` None)."""
    from zm_api import cases, tasks

    wanted = set(codes)
    if user_id is None or not wanted:
        return wanted
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        found = await tasks._cases_by_code(conn, wanted)
    return {code for code, c in found.items() if await cases.visible(ctx, user_id, c, me.levels)}


def message(rule: Rule, code: str | None) -> str:
    return f"{rule.label} is already used by {code or 'another case'}"


def errors(
    clashes: Iterable[Clash], sent: Collection[str], seen: Collection[str], path: str | None = None
) -> list[FieldError]:
    """One error on each of a rule's fields the person sent (or at `path`), naming the other case
    only when they may see it."""
    out = []
    for c in clashes:
        said_ = message(c.rule, c.holder.code if c.holder.code in seen else None)
        for p in [path] if path else [f"/{f}" for f in c.rule.fields if f in sent]:
            out.append(FieldError(path=p, message=said_))
    return out


@asynccontextmanager
async def said(
    ctx: ClientContext, user_id: UUID | None, sent: Collection[str], path: str | None = None
) -> AsyncIterator[None]:
    """`Taken` in the block becomes a 422 for the person (`user_id` None: the system). Wrap the
    whole transaction, so it has ended before the other case's visibility is read."""
    try:
        yield
    except Taken as e:
        seen = await _seen(ctx, user_id, [c.holder.code for c in e.clashes])
        found = errors(e.clashes, sent, seen, path)
        detail = "; ".join(dict.fromkeys(x.message for x in found))
        raise UniqueRefused(detail, errors=found) from None


async def found_now(
    conn: AsyncConnection, rules: Sequence[Rule], case_id: UUID | None, values: Mapping[str, Any]
) -> list[Clash]:
    """What `claim` would find, without reserving or locking: for a form being filled."""
    if not any(f in values for r in rules for f in r.fields):
        return []
    out = []
    saved = await _current(conn, case_id) | values
    for rule, value in _wanted(rules, saved, await _waiting(conn, case_id), values):
        if others := await _others(conn, rule, value, case_id):
            out.append(Clash(rule, others[0]))
    return out


# --- a clash the rule only warns about -----------------------------------------------------------


@dataclass(frozen=True)
class OpenClash:
    id: int
    label: str
    codes: list[str] = field(default_factory=list)
    accepted_by: str | None = None
    accepted_reason: str | None = None
    accepted_at: datetime | None = None

    @property
    def message(self) -> str:
        return f"{self.label} is already used by {' and '.join(self.codes) or 'another case'}"


async def clashes_of(
    conn: AsyncConnection, rules: Sequence[Rule], case_id: UUID
) -> list[OpenClash]:
    """The case's values another case held first, for its approver; one the other case has since
    given up is no clash any more."""
    if not rules:
        return []
    rows = (
        await conn.execute(
            text(
                "select v.id, v.rule, v.fingerprint, u.name, v.accepted_reason, v.accepted_at"
                " from app.unique_values v left join app.users u on u.id = v.accepted_by"
                " where v.case_id = :c and v.clash order by v.id"
            ),
            {"c": case_id},
        )
    ).all()
    by_id = {r.id: r for r in rules}
    out = []
    for r in rows:
        rule = by_id.get(r.rule)
        others = await _others(conn, rule, r.fingerprint, case_id) if rule else []
        if rule and others:
            codes = [h.code for h in others]
            out.append(OpenClash(r.id, rule.label, codes, r.name, r.accepted_reason, r.accepted_at))
    return out


async def clashes_for(
    ctx: ClientContext, user_id: UUID, rules: Sequence[Rule], case_id: UUID
) -> list[OpenClash]:
    """`clashes_of` as the user reads them: a case they may not see isn't named."""
    async with ctx.db.connect() as conn:
        found = await clashes_of(conn, rules, case_id)
    seen = await _seen(ctx, user_id, {code for c in found for code in c.codes})
    return [replace(c, codes=[x for x in c.codes if x in seen]) for c in found]


async def accept(
    conn: AsyncConnection, ids: Sequence[int], by: UUID, reason: str, submission: UUID
) -> None:
    await conn.execute(
        text(
            "update app.unique_values set accepted_by = :u, accepted_reason = :r,"
            " accepted_at = now(), accepted_submission = :s"
            " where id = any(:ids) and accepted_at is null"
        ),
        {"u": by, "r": reason, "s": submission, "ids": list(ids)},
    )


# --- the form's check ----------------------------------------------------------------------------


class UniqueClashOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    fields: list[str]
    """The rule's fields on this form."""
    message: str
    case_code: str | None
    """The other case, when the person may see it."""
    refused: bool
    """False: the rule only warns, and an approver decides."""


async def check_form(
    ctx: ClientContext,
    user_id: UUID,
    values: Mapping[str, Any],
    *,
    flow: str | None = None,
    task_id: str | None = None,
    missing: UUID | None = None,
) -> list[UniqueClashOut]:
    """For a form the user may fill (a flow they may start, an open task of theirs, or details
    asked of them, #424; else 404):
    its values so far that another case holds. Fields that aren't on the form are ignored."""
    from zm_api import missing_details, tasks

    case_id: UUID | None
    if missing is not None:
        asked = await missing_details._load(ctx, user_id, missing)
        form, case_id = asked.form, asked.row.case_id
        rules = rules_for(asked.live.workflow, asked.row.flow)
    elif task_id is not None:
        view = await tasks.open_task(ctx, user_id, task_id)
        if not view.editable:
            raise NotFound("No such task")
        form, case_id, rules = view.form, view.case.id, view.unique
    else:
        async with ctx.db.connect() as conn:
            me = await tasks.person(conn, user_id)
            active = await tasks._active(conn)
        tasks.startable_flow(active, str(flow), me.groups)
        form = tasks.visible_form(active.forms[f"start:{flow}"], me.levels)
        case_id, rules = None, rules_for(active.workflow, str(flow))
    props = form["schema"].get("properties", {})
    mine = {k: v for k, v in values.items() if k in props}
    async with ctx.db.connect() as conn:
        clashes = await found_now(conn, rules, case_id, mine)
    seen = await _seen(ctx, user_id, [c.holder.code for c in clashes])
    out = []
    for c in clashes:
        code = c.holder.code if c.holder.code in seen else None
        out.append(
            UniqueClashOut(
                fields=[f for f in c.rule.fields if f in props],
                message=message(c.rule, code),
                case_code=code,
                refused=c.rule.on_clash == "refuse",
            )
        )
    return out


# --- publishing a rule ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Held:
    """One case's value of a rule, as `scan` reads it."""

    case_id: UUID
    code: str
    fingerprint: str


@dataclass(frozen=True)
class Found:
    rule: Rule
    held: list[Held]

    @property
    def groups(self) -> list[list[str]]:
        """The case codes that share one value, first holder first."""
        by: dict[str, list[str]] = {}
        for h in self.held:
            by.setdefault(h.fingerprint, []).append(h.code)
        return [codes for codes in by.values() if len(codes) > 1]

    @property
    def seen(self) -> str:
        """Names exactly these clashes: the owner's decision holds for no others."""
        body = json.dumps([self.rule.signature[0:2], sorted(self.groups)], default=list)
        return hashlib.sha256(body.encode()).hexdigest()


def changed(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> tuple[list[Rule], list[str]]:
    """The rules of `new` whose reservations must be made again, and the ids of those gone."""
    was = {r.id: r for r in rules_of(old)} if old else {}
    now = {r.id: r for r in rules_of(new)}
    fresh = [r for k, r in now.items() if k not in was or was[k].signature != r.signature]
    return fresh, sorted(set(was) - set(now))


async def scan(conn: AsyncConnection, rules: Iterable[Rule]) -> list[Found]:
    """Every counted case's value of each rule, the oldest case first; also what its waiting
    submissions may still make of it, as `claim` reserves. One being deleted for good only keeps
    what it holds, so a value it has given up is no clash for the owner to settle."""
    from zm_api.lookups import CASE_STATUS_SQL, ENDING_SQL

    waiting: dict[UUID, list[Waiting]] = {}
    for w in await conn.execute(
        text(
            f'select case_id, operaton_task_id as task, "values" as v from app.submissions'
            f" where {_WAITING}"
        )
    ):
        waiting.setdefault(w.case_id, []).append((w.task, w.v))
    out = []
    for rule in rules:
        rows = await conn.execute(
            text(
                f"select c.id, c.code, {ENDING_SQL} as state, c.archived_at, c.deleting_at, l.found"
                " from app.cases c"
                f" {CASE_STATUS_SQL} left join lateral (select jsonb_object_agg(x.field, x.value)"
                " as found from (select distinct on (field) field, value from app.case_values v"
                " where v.case_id = c.id and v.field = any(:f) order by field, at desc, id desc) x"
                ") l on true where c.flow_key = any(:flows) and (c.deleting_at is null or exists"
                " (select 1 from app.unique_values u where u.case_id = c.id and u.rule = :r))"
                " order by c.created_at, c.id"
            ),
            {"f": list(rule.fields), "flows": list(rule.flows), "r": rule.id},
        )
        held = []
        for r in rows:
            if _counts(rule, r):
                saved = r.found or {}
                values = _reachable(rule, saved, waiting.get(r.id, ()))
                held += [Held(r.id, r.code, v) for v in values]
        out.append(Found(rule, held))
    return out


async def _waits(conn: AsyncConnection, broken: Sequence[Found]) -> list[Found]:
    """Those of `broken` the owner hasn't decided on as they are now."""
    if not broken:
        return []
    rows = await conn.execute(text("select rule, clashes from app.unique_decisions"))
    said_ = {r.rule: r.clashes for r in rows}
    return [f for f in broken if said_.get(f.rule.id) != f.seen]


async def undecided(
    conn: AsyncConnection, old: Mapping[str, Any] | None, new: Mapping[str, Any]
) -> tuple[list[Found], list[Found]]:
    """The rules the draft adds or changes that running cases already break: `(all, those the
    owner hasn't decided on)`."""
    fresh, _ = changed(old, new)
    if not fresh:
        return [], []
    broken = [f for f in await scan(conn, fresh) if f.groups]
    return broken, await _waits(conn, broken)


def refuse_undecided(waiting: Sequence[Found]) -> None:
    if waiting:
        raise UnprocessableContent(
            "Cases already clash under a unique rule: correct their values, or decide to keep"
            " them, in Publish",
            errors=[FieldError(path=f"unique.{f.rule.id}", message=summary(f)) for f in waiting],
        )


SHOWN = 3


def summary(found: Found) -> str:
    """ "CA code: 2 values are held by more than one case (MX-0001 and MX-0004; …)"."""
    groups = [" and ".join(g[:SHOWN]) + ("…" if len(g) > SHOWN else "") for g in found.groups]
    n = len(groups)
    named = "; ".join(groups[:SHOWN]) + ("; …" if n > SHOWN else "")
    held = "1 value is" if n == 1 else f"{n} values are"
    return f"{found.rule.label}: {held} held by more than one case ({named})"


async def apply(
    ctx: ClientContext,
    conn: AsyncConnection,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any],
) -> tuple[str, ...]:
    """In the publish's transaction, once `new` is the live release: the changed rules'
    reservations made again from every case's values. The oldest case of a clash keeps the value;
    the others keep theirs too, flagged. Returns a warning for each rule with clashes; 422 on a
    live client for one the owner hasn't decided on, as one may have come while the release was
    deployed (publishing again is safe: the same deployment is found)."""
    fresh, gone = changed(old, new)
    if not fresh and not gone:
        return ()
    await _rules_lock(conn, exclusive=True)
    every = await scan(conn, fresh)
    broken = [f for f in every if f.groups]
    if broken and ctx.client.stage == "live":
        refuse_undecided(await _waits(conn, broken))
    ids = gone + [r.id for r in fresh]
    kept = await conn.execute(
        text(
            "delete from app.unique_values where rule = any(:r)"
            " returning rule, fingerprint, case_id, accepted_by, accepted_reason, accepted_at,"
            " accepted_submission"
        ),
        {"r": ids},
    )
    accepted = {(r.rule, r.fingerprint, r.case_id): r for r in kept if r.accepted_at is not None}
    warnings = []
    for found in every:
        first: set[str] = set()
        rows = []
        for h in found.held:
            was = accepted.get((found.rule.id, h.fingerprint, h.case_id))
            rows.append(
                {
                    "r": found.rule.id,
                    "f": h.fingerprint,
                    "c": h.case_id,
                    "x": h.fingerprint in first,
                    "by": was.accepted_by if was else None,
                    "why": was.accepted_reason if was else None,
                    "at": was.accepted_at if was else None,
                    # still waiting for the engine: `release` finds what it accepted by this
                    "sub": was.accepted_submission if was else None,
                }
            )
            first.add(h.fingerprint)
        if rows:
            await conn.execute(
                text(
                    "insert into app.unique_values (rule, fingerprint, case_id, clash, accepted_by,"
                    " accepted_reason, accepted_at, accepted_submission)"
                    " values (:r, :f, :c, :x, :by, :why, :at, :sub)"
                ),
                rows,
            )
        if found.groups:
            warnings.append(summary(found) + "; they keep it, and no other case can take it")
    await conn.execute(text("delete from app.unique_decisions"))
    return tuple(warnings)


class UniqueGroupsOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    rule: str
    """`<flow>.<key>`."""
    label: str
    groups: list[list[str]]
    """The cases that share one value, the one that held it first in front."""
    decided: bool
    """The owner chose to publish with these clashes as they are."""


async def listed(ctx: ClientContext) -> list[UniqueGroupsOut]:
    """What the owner decides before publishing. Nothing before the client is live: its cases are
    the rehearsal's, which Release removes, so Publish only warns."""
    if ctx.client.stage != "live":
        return []
    async with ctx.db.connect() as conn:
        draft = await _draft(conn)
        old = await releases.active_release(conn)
        try:
            every, waiting = await undecided(conn, old.workflow if old else None, draft)
        except (ValueError, KeyError, TypeError, AttributeError):
            return []  # a broken draft: validate says why
    open_ = {f.rule.id for f in waiting}
    return [
        UniqueGroupsOut(
            rule=f.rule.id, label=f.rule.label, groups=f.groups, decided=f.rule.id not in open_
        )
        for f in every
    ]


class UniqueDecisionIn(BaseModel):
    groups: list[list[str]]
    """The clashes as the owner saw them; 409 when they have changed since."""


routes = owner_router()
CLASHES = "/clients/{client_id}/draft/unique-clashes"


@routes.get(CLASHES)
async def get_unique_clashes(client_id: UUID, ctx: OwnedClient) -> list[UniqueGroupsOut]:
    """The cases that already break a unique rule the draft adds or changes: Publish waits until
    each rule is decided, or the values are corrected."""
    return await listed(ctx)


@routes.put(CLASHES + "/{rule}")
async def keep_unique_clashes(
    client_id: UUID,
    rule: Annotated[str, Path(max_length=200)],
    body: UniqueDecisionIn,
    ctx: OwnedClient,
    owner: OwnerCtx,
) -> list[UniqueGroupsOut]:
    """Publish the rule with these clashes: the cases keep their values, and no other case can
    take them."""
    async with ctx.db.begin() as conn:
        draft = await _draft(conn, lock=True)  # publish holds it too: no decision mid-publish
        old = await releases.active_release(conn)
        every, _ = await undecided(conn, old.workflow if old else None, draft)
        found = next((f for f in every if f.rule.id == rule), None)
        if found is None or sorted(found.groups) != sorted(body.groups):
            raise Conflict("These clashes have changed; look at them again")
        await conn.execute(
            text(
                "insert into app.unique_decisions (rule, clashes, decided_by) values (:r, :c, :by)"
                " on conflict (rule) do update set clashes = excluded.clashes,"
                " decided_by = excluded.decided_by, decided_at = now()"
            ),
            {"r": rule, "c": found.seen, "by": owner.owner_id},
        )
    return await listed(ctx)


# --- the client app ------------------------------------------------------------------------------


class UniqueCheckIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    flow: str | None = None
    """The flow whose start form is being filled…"""
    task_id: str | None = None
    """…or the open task…"""
    missing_details: UUID | None = None
    """…or the request for missing details. Exactly one of the three."""
    values: dict[str, Any] = {}


app_routes = client_router()


@app_routes.post("/unique-check")
async def check_unique(
    body: UniqueCheckIn, ctx: ClientCtx, uid: UserId, request: Request
) -> list[UniqueClashOut]:
    """Whether another case already holds a unique value on a form being filled (issue 481).
    Reserves nothing: starting or submitting checks again. 429 past 60 checks a minute: it tells
    whether a value exists, in cases the person may not see too."""
    if not request.app.state.unique_limit.allow(f"{ctx.client.id}/{uid}"):
        raise TooManyRequests(retry_after=60)
    if [body.flow, body.task_id, body.missing_details].count(None) != 2:
        raise BadRequest("Send exactly one of flow, task_id and missing_details")
    return await check_form(
        ctx,
        uid,
        body.values,
        flow=body.flow,
        task_id=body.task_id,
        missing=body.missing_details,
    )
