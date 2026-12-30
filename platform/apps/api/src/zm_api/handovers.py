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
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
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


async def cancel(conn: AsyncConnection, task_ids: Iterable[str], only: UUID | None = None) -> None:
    """Cancel the unsettled submissions of the tasks and keep their answers as drafts, in the
    caller's transaction, once the engine handed the steps on (or did so by itself). `only`: that
    submission, for one that finds its own step handed on: the new holder may have sent theirs."""
    rows = (
        await conn.execute(
            text(
                "update app.submissions set status = 'failed', last_error = :why,"
                " updated_at = now() where operaton_task_id = any(:ids) and status = 'pending'"
                " and (cast(:only as uuid) is null or id = cast(:only as uuid))"
                " returning id, case_id, task_def_key, operaton_task_id, form_key,"
                ' release_version, "values", comment, submitted_by, created_at'
            ),
            {"ids": list(task_ids), "why": HANDED_ON, "only": only},
        )
    ).all()
    for row in rows:
        await uniques.release(conn, row.id)  # what it accepted; its own values while it may land
        await step_drafts.keep(conn, row)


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
