"""A step handed on while a submission of it isn't settled (issue 506).

A submission is recorded `pending` before the engine hears of it. When the engine gives no clear
answer it stays so, and the reconciler finds out what happened or sends it once more. Whoever hands
the step on meanwhile decides what becomes of it:

- **The engine already took it**: the completion stands and the hand-over is refused (409).
- **It didn't**: the hand-over cancels the submission in the transaction that records the hand-over,
  so nothing sends it later. Its answers go into the step's draft (`step_drafts`), never submitted,
  for the new holder to review; the decision isn't among them, as it is made by submitting. A
  hand-over that is put back leaves the submission as it was.
- **It takes it later still**: a request that timed out here may be on its way for a while. The
  engine completed the step with those answers, so they are saved after all (`landed`). Each
  completion carries its submission's id (`MARK`), as several of one step may have been cancelled.
  A cancelled one is looked at, and keeps its unique values, until the step has ended.

Handing on, taking, submitting and retrying hold the case's one lock (`reassign.moving`), so each
sees the step as the one before left it. So do the writers of its values: a submission from its
checks until it is saved, a correction and a missing detail (issue 477). The engine's own timers
don't hold it: a retry compares the step with whose it was when it was submitted
(`Submission.assignment`).

A completion is never applied twice. A submission has one row per `Idempotency-Key`, a task one live
submission, and the engine completes a task once. A lost answer is read from the task's history."""

import copy
import json
import logging
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import reassign, step_drafts, tasks, uniques
from zm_api.context import ClientContext
from zm_api.errors import Conflict, NotFound
from zm_api.operaton import OperatonError
from zm_api.uniques import HANDED_ON
from zm_compiler import GRANT

_log = logging.getLogger("zm_api.handovers")

SUBMITTED = "This step was already submitted"
CHANGED = "This step changed hands just now. Look at it again"
ENDED = f"{HANDED_ON}. It ended without this submission"
MARK = "zm:submission"
"""The variable a completion sets to its submission's id: one command for the engine, so the
step's history says which submission it took. No field can have this name (`FIELD_KEY` in
`zm_schema.semantics` takes no colon), so it never replaces an answer a route reads."""


class HandedOn(Conflict):
    """The step is not whose it was when they looked."""


class _Held:
    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        try:
            yield self._conn
        finally:
            await self._conn.rollback()  # as a connection given back to the pool

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        async with self._conn.begin():
            yield self._conn


def on(ctx: ClientContext, held: AsyncConnection) -> ClientContext:
    """`ctx` whose database is the one connection of `reassign.moving`, for what runs within it:
    whoever holds a case's lock never waits for the pool, which others waiting may have emptied.
    One transaction at a time, and none left open."""
    within = copy.copy(ctx)
    object.__setattr__(within, "db", _Held(held))
    return within


class _Reading:
    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        yield self._conn


def reading(ctx: ClientContext, conn: AsyncConnection) -> ClientContext:
    """`ctx` for what only reads within the open transaction of `conn`, on that connection and not
    a second one (#749). The transaction and its locks go on; there is no `begin`: whatever writes
    can't run on it. One read at a time."""
    within = copy.copy(ctx)
    object.__setattr__(within, "db", _Reading(conn))
    return within


async def refuse_if_moved(
    ctx: ClientContext,
    task: Mapping[str, Any],
    offered: frozenset[tuple[str | None, str | None]] | None = None,
    now: Mapping[str, Any] | None = None,
) -> None:
    """Within `moving`: 409 when the step isn't whose it was when `task` was read. One nobody holds
    must still be offered to the same people (`offered`, where the caller read it). `now`: the
    task as read within the lock."""
    now = now or await ctx.operaton.get_task(task["id"])
    if any(now.get(k) != task.get(k) for k in ("assignee", "owner", "delegationState")):
        raise HandedOn(CHANGED)
    if offered is not None and now.get("assignee") is None:
        if tasks.offered_to(await ctx.operaton.identity_links(task["id"])) != offered:
            raise HandedOn(CHANGED)


async def granted(ctx: ClientContext, task_id: str) -> str | None:
    """Whom a person gave the step to by hand (`zm_compiler.GRANT`), which a later deadline leaves
    to them. Written with `grant`."""
    value: str | None = await ctx.operaton.task_variable(task_id, GRANT)
    return value


async def grant(ctx: ClientContext, task_id: str, value: str | None) -> None:
    """`value`: `granted`'s own, to put it back, or `grant_of` groups; None: nobody, as once the
    step was given to one person."""
    await ctx.operaton.set_task_local(task_id, {GRANT: value})


def grant_of(groups: Iterable[str], before: str | None = None) -> str:
    """The grant to `groups`, beside those of `before`."""
    found = {g for g in (before or "").split(",") if g} | set(groups)
    return f",{','.join(sorted(found))},"


Links = dict[str, set[str]]
"""The groups (`groupId`) and people (`userId`) a step is offered to."""


async def links_of(ctx: ClientContext, task_id: str) -> Links:
    links = await ctx.operaton.identity_links(task_id)
    return {k: {x[k] for x in links if x.get(k)} for k in ("groupId", "userId")}


def but(links: Links, without: Links) -> Links:
    return {k: v - without[k] for k, v in links.items()}


async def offer(ctx: ClientContext, task_id: str, links: Links) -> None:
    for group in sorted(links["groupId"]):
        await ctx.operaton.add_candidate_group(task_id, group)
    for user in sorted(links["userId"]):
        await ctx.operaton.add_candidate_user(task_id, user)


async def withdraw(ctx: ClientContext, task_id: str, links: Links) -> None:
    for group in sorted(links["groupId"]):
        await ctx.operaton.delete_candidate_group(task_id, group)
    for user in sorted(links["userId"]):
        await ctx.operaton.delete_candidate_user(task_id, user)


GIVEN = "zm_given"
"""Issue 712: the task's own variable while a supervisor has given it to several people: who it was
offered to before and the `GRANT` it had, and `to`, everyone it was given to since:
`{"groupId", "userId", "granted", "to"}` as JSON."""


@dataclass(frozen=True)
class First:
    """What `GIVEN` says."""

    links: Links
    granted: str | None
    to: frozenset[str]


@dataclass(frozen=True)
class Offer:
    """Who may take a step, and what is noted of it."""

    links: Links
    granted: str | None
    first: First | None = None

    def _before(self) -> tuple[Links, str | None]:
        """Who had it before it was given to several, with whoever a deadline or an escalation has
        offered it to since. A group handed the step by hand since keeps it past a deadline."""
        if self.first is None:
            return self.links, self.granted
        first, groups = self.first, self.links["groupId"]
        links = {
            "groupId": first.links["groupId"] | groups,
            "userId": first.links["userId"] | (self.links["userId"] - first.to),
        }
        by_hand = {g for g in groups if f",{g}," in (self.granted or "")}
        return links, grant_of(by_hand, first.granted) if by_hand else first.granted

    def to_several(self, people: Iterable[str]) -> "Offer":
        """Offered to `people` alone, who keep it past a later deadline."""
        them = frozenset(people)
        links, granted = self._before()
        first = First(links, granted, them | (self.first.to if self.first else frozenset()))
        return Offer({"groupId": set(), "userId": set(them)}, grant_of(them), first)

    def back(self) -> "Offer":
        """Offered as before it was given to several; itself when it wasn't."""
        return self if self.first is None else Offer(*self._before())


async def first_of(ctx: ClientContext, task_id: str) -> First | None:
    value = await ctx.operaton.task_variable(task_id, GIVEN)
    if not value:
        return None
    kept = json.loads(value)
    links = {k: set(kept[k]) for k in ("groupId", "userId")}
    return First(links, kept["granted"], frozenset(kept["to"]))


async def note_first(ctx: ClientContext, task_id: str, first: First | None) -> None:
    value = None
    if first is not None:
        kept: dict[str, Any] = {k: sorted(v) for k, v in first.links.items()}
        value = json.dumps(kept | {"granted": first.granted, "to": sorted(first.to)})
    await ctx.operaton.set_task_local(task_id, {GIVEN: value})


_GIVEN_TO = text(
    "select v.task_id_ as task_id, array_agg(u.name order by u.name) as names"
    " from operaton.act_ru_variable v"
    " join operaton.act_ru_identitylink l on l.task_id_ = v.task_id_ and l.type_ = 'candidate'"
    " join app.users u on u.id::text = l.user_id_"
    " where v.name_ = :name and v.text_ is not null and v.task_id_ = any(:ids) group by v.task_id_"
)


async def given_to(ctx: ClientContext, task_ids: Iterable[str]) -> dict[str, list[str]]:
    """The names of those who may take each of these steps that was given to several people."""
    if not (ids := list(task_ids)):
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(_GIVEN_TO, {"name": GIVEN, "ids": ids})
        return {r.task_id: list(r.names) for r in rows.all()}


async def offer_of(ctx: ClientContext, task_id: str) -> Offer:
    links = await links_of(ctx, task_id)
    return Offer(links, await granted(ctx, task_id), await first_of(ctx, task_id))


async def change_offer(ctx: ClientContext, task_id: str, now: Offer, want: Offer) -> None:
    """From `now` to `want`: `GRANT` before the links, so a deadline that fires in between leaves
    them alone, and offered before withdrawn, so it is never out of everyone's reach. Who had it
    before is noted first and forgotten last: cut short, it is still known."""
    if want.first is not None and want.first != now.first:
        await note_first(ctx, task_id, want.first)
    if want.granted != now.granted:
        await grant(ctx, task_id, want.granted)
    await offer(ctx, task_id, but(want.links, now.links))
    await withdraw(ctx, task_id, but(now.links, want.links))
    if want.first is None and now.first is not None:
        await note_first(ctx, task_id, None)


async def offer_as_before(ctx: ClientContext, task_id: str) -> None:
    """Undo that it was given to several people, before it is let go."""
    now = await offer_of(ctx, task_id)
    await change_offer(ctx, task_id, now, now.back())


async def hand_to_one(ctx: ClientContext, task_id: str, user_id: str) -> None:
    """Give the step to one person, within `handing`: nobody else was given it by hand any more, and
    a release offers it as it was before several were. The offer first: cut short, whoever had the
    step has it still, and it is offered as before."""
    now = await offer_of(ctx, task_id)
    try:
        await change_offer(ctx, task_id, now, replace(now.back(), granted=None))
        await ctx.operaton.hand(task_id, user_id)
    except BaseException:
        try:
            await change_offer(ctx, task_id, await offer_of(ctx, task_id), now)
        except Exception:
            _log.exception("couldn't offer task %s as before", task_id)
        raise


@dataclass(frozen=True)
class Ended:
    """How a task ended: completed with submission `by`, None if it was sent before completions
    carried their submission's id; or otherwise, as when its stage was stopped."""

    completed: bool
    by: str | None = None

    def took(self, submission: UUID) -> bool:
        return self.completed and self.by in (None, str(submission))


async def ended(ctx: ClientContext, task_id: str) -> Ended | None:
    """What a lost answer would have said; None while the task is open."""
    history = await ctx.operaton.history_task(task_id)
    if history and not history[0].get("endTime"):
        return None
    if not history or history[0].get("deleteReason") != "completed":
        return Ended(False)
    marks = await ctx.operaton.history_updates(history[0]["activityInstanceId"], MARK)
    return Ended(True, marks[-1]["value"] if marks else None)


async def _live(conn: AsyncConnection, task_ids: list[str]) -> list[Any]:
    rows = (
        await conn.execute(
            text(
                "select operaton_task_id, status from app.submissions where"
                " operaton_task_id = any(:ids) and status in ('pending', 'completed', 'committed')"
            ),
            {"ids": task_ids},
        )
    ).all()
    await conn.rollback()  # nothing stays open across the engine calls
    return list(rows)


@asynccontextmanager
async def handing(
    ctx: ClientContext, case_id: UUID, task_ids: Iterable[str]
) -> AsyncIterator[AsyncConnection]:
    """`reassign.moving`, to hand on steps of the case: 409 when one was submitted already, also
    when the engine turns out to have taken it while the step was being handed on."""
    async with reassign.moving(ctx, case_id) as conn:
        live = await _live(conn, list(task_ids))
        waiting = [s.operaton_task_id for s in live if s.status == "pending"]

        async def taken() -> bool:
            found = [await ended(ctx, t) for t in waiting]
            return any(e is not None and e.completed for e in found)

        if len(waiting) < len(live) or await taken():
            raise Conflict(SUBMITTED)
        try:
            yield conn
        except (NotFound, OperatonError) as e:
            if await taken():
                raise Conflict(SUBMITTED) from e
            raise


async def cancel(
    conn: AsyncConnection,
    task_ids: Iterable[str],
    only: UUID | None = None,
    why: str | None = tasks.HANDED_ON,
) -> list[str]:
    """Cancel the unsettled submissions of the tasks and keep their answers as drafts, in the
    caller's transaction, once the engine handed the steps on (or did so by itself). `only`: that
    submission, for one that finds its own step handed on: the new holder may have sent theirs.
    `why`: for the senders that were told it is saved (issue 747); None when they needn't hear.
    Returns the steps' keys."""
    from zm_api import sending  # it reads this module

    rows = (
        await conn.execute(
            text(
                "update app.submissions set status = 'failed',"
                # issue 747: without an error the engine never heard of it, so nothing can land
                " last_error = case when last_error is null then :ended else :why end,"
                " updated_at = now() where operaton_task_id = any(:ids) and status = 'pending'"
                " and (cast(:only as uuid) is null or id = cast(:only as uuid))"
                " returning id, case_id, task_def_key, operaton_task_id, form_key,"
                ' release_version, "values", comment, submitted_by, created_at,'
                " created_at < now() - make_interval(secs => :answered) as told"
            ),
            {
                "ids": list(task_ids),
                "why": HANDED_ON,
                "ended": ENDED,
                "only": only,
                "answered": sending.ANSWER_IN,
            },
        )
    ).all()
    for row in rows:
        await uniques.release(conn, row.id)  # what it accepted; its own values while it may land
        await step_drafts.keep(conn, row)
        if why is not None and row.told:
            await tasks._tell_sender(conn, row, row.task_def_key, why)
    return [row.task_def_key for row in rows]


async def settled(conn: AsyncConnection, task_id: str, only: UUID | None = None) -> None:
    """The engine never takes the task's cancelled submissions any more, as the task ended without
    them (`only`: that one, as it was never sent). In the caller's transaction: nobody looks for
    them again (`landed`) and their unique values are free."""
    gone = await conn.execute(
        text(
            "update app.submissions set last_error = :ended, updated_at = now()"
            " where operaton_task_id = :t and status = 'failed' and last_error = :why"
            " and (cast(:only as uuid) is null or id = cast(:only as uuid)) returning id"
        ),
        {"ended": ENDED, "t": task_id, "why": HANDED_ON, "only": only},
    )
    for submission in gone.scalars().all():
        await uniques.release(conn, submission)


async def landed(ctx: ClientContext, conn: AsyncConnection, case_id: UUID) -> None:
    """Within `reassign.moving`: a submission cancelled as its step was handed on whose completion
    the engine took after all is `completed` again, for the reconciler to save. For as long as the
    step is open: once it ended, the others are `settled` (by `tasks.commit`, if one was taken)."""
    rows = (
        await conn.execute(
            text(
                f"select s.id, s.operaton_task_id {_CANCELLED}"
                " and s.case_id = :c order by s.created_at, s.id"
            ),
            {"c": case_id, "why": HANDED_ON},
        )
    ).all()
    await conn.rollback()  # nothing stays open across the engine calls
    for task_id in dict.fromkeys(r.operaton_task_id for r in rows):
        if (end := await ended(ctx, task_id)) is None:
            continue
        # one without an id is the first: it was sent before any of the others could be
        took = next((r.id for r in rows if r.operaton_task_id == task_id and end.took(r.id)), None)
        async with conn.begin():
            if took is None:
                await settled(conn, task_id)
                continue
            await conn.execute(
                text(
                    "update app.submissions set status = 'completed'"
                    " where id = :id and status = 'failed'"
                ),
                {"id": took},
            )


_CANCELLED = (  # while another one waits for the engine's answer, that comes first
    "from app.submissions s where s.status = 'failed' and s.last_error = :why"
    " and not exists (select 1 from app.submissions o"
    " where o.operaton_task_id = s.operaton_task_id"
    " and o.status in ('pending', 'completed', 'committed'))"
)


async def cancelled_cases(conn: AsyncConnection) -> list[UUID]:
    """The cases `landed` has something to look at in, not one being deleted."""
    found = await conn.execute(
        text(
            f"select distinct s.case_id {_CANCELLED} and not exists (select 1 from app.cases c"
            " where c.id = s.case_id and c.deleting_at is not null)"
        ),
        {"why": HANDED_ON},
    )
    return list(found.scalars())
