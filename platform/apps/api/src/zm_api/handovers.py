"""A step handed on while a submission of it isn't settled (issue 506).

A submission is recorded `pending` before the engine hears of it. When the engine gives no clear
answer it stays so, and the reconciler finds out what happened or sends it once more. Whoever hands
the step on meanwhile decides what becomes of it:

- **The engine already took it**: the completion stands and the hand-over is refused (409).
- **It didn't**: the hand-over cancels the submission in the transaction that records the hand-over,
  so nothing sends it later. Its answers go into the step's draft (`step_drafts`), never submitted,
  for the new holder to review; the decision isn't among them, as it is made by submitting. A
  hand-over that is put back leaves the submission as it was.

Handing on, taking, submitting and retrying hold the case's one lock (`reassign.moving`), so each
sees the step as the one before left it. The engine's own timers don't hold it: a retry compares the
step with whose it was when it was submitted (`Submission.assignment`).

A completion is never applied twice. A submission has one row per `Idempotency-Key`, a task one live
submission, and the engine completes a task once. A lost answer is read from the task's history."""

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import reassign, step_drafts, uniques
from zm_api.context import ClientContext
from zm_api.errors import Conflict, NotFound
from zm_api.operaton import OperatonError

SUBMITTED = "This step was already submitted"
HANDED_ON = "the step was handed on; its answers are kept as a draft"


class HandedOn(Conflict):
    """The step is not whose it was when they looked."""


async def completed(ctx: ClientContext, task_id: str) -> bool:
    """Whether the engine completed the task: what a lost answer would have said."""
    history = await ctx.operaton.history_task(task_id)
    return bool(
        history and history[0].get("endTime") and history[0].get("deleteReason") == "completed"
    )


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
            return any([await completed(ctx, t) for t in waiting])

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
    submission, for a caller outside `reassign.moving`: the new holder may have sent theirs."""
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
        await uniques.release(conn, row.id)
        await step_drafts.keep(conn, row)
