"""Saved submits on their way to the engine (issue 747): a submit is saved, its person is answered
within seconds, and it is sent in its turn. Each client has a line of its own in each API process.

The row in `app.submissions` is what counts: this line is in memory only, and whatever it loses (a
restart, a crash) the worker sends (`tasks.reconcile`)."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Literal
from uuid import UUID
from weakref import WeakKeyDictionary

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import delegation, handovers, reassign, tasks
from zm_api.context import ClientContext
from zm_api.errors import ApiError, Conflict

_log = logging.getLogger("zm_api.sending")

ANSWER_IN = 5.0
"""Seconds after which whoever submitted is told that it is saved, and needn't wait for the rest."""
AGAIN = 10.0
"""Seconds before an engine that doesn't answer is asked again."""
MOST = 200
"""Submits of a client that may wait at once: one more gets 503, and its page tries again."""
SLOW = 60.0
"""Seconds on the way after which a submit is worth a line in the log."""
TAKEN_BACK = "its sender took it back to change it"
SENT = "It is being sent already, so it can't be changed any more"


class Silent(Exception):
    """The engine didn't answer, and hasn't been told anything of the submission yet."""


@dataclass(eq=False)
class _Saved:
    ctx: ClientContext
    sub: tasks.Submission
    send: Callable[[], Awaitable[tasks.Submission]]
    done: asyncio.Future[tasks.Submission]
    since: float = field(default_factory=time.monotonic)
    late: bool = False
    """Its person was told that it is saved: what becomes of it reaches them as a notice."""
    logged: bool = False


@dataclass
class _Line:
    saved: dict[UUID, _Saved] = field(default_factory=dict)
    """Those nobody knows the end of yet, the ones being sent too."""
    waiting: deque[_Saved] = field(default_factory=deque)
    senders: set[asyncio.Task[None]] = field(default_factory=set)


_lines: WeakKeyDictionary[AsyncEngine, _Line] = WeakKeyDictionary()


def _line(ctx: ClientContext) -> _Line:
    return _lines.setdefault(ctx.db, _Line())


def refuse_if_long(ctx: ClientContext) -> None:
    if len(_line(ctx).saved) >= MOST:
        raise PoolTimeout("too many submits are waiting")  # 503, as `errors._busy`


def put(
    ctx: ClientContext, sub: tasks.Submission, send: Callable[[], Awaitable[tasks.Submission]]
) -> None:
    """Send `sub`, saved just now, after those saved before it. No more senders than turns, and each
    asks for one turn at a time, so whoever else changes a case waits behind a few sends only."""
    line = _line(ctx)
    one = _Saved(ctx, sub, send, asyncio.get_running_loop().create_future())
    line.saved[sub.id] = one
    line.waiting.append(one)
    if sum(not s.done() for s in line.senders) < reassign.AT_ONCE:
        sender = asyncio.create_task(_work(line))
        line.senders.add(sender)
        sender.add_done_callback(line.senders.discard)


def told(ctx: ClientContext, submission_id: UUID) -> bool:
    """Its person was told that it is saved, and hears the rest only as a notice."""
    one = _line(ctx).saved.get(submission_id)
    return one is not None and one.late


async def answer(ctx: ClientContext, sub: tasks.Submission, until: float) -> tasks.Submission:
    """What became of `sub`, with what the engine refused it for raised; still `pending` when that
    isn't known by `until` (`time.monotonic`). Another process may be sending it: the request
    there began first, so its 202 comes first too, and that process gives the notice."""
    while (one := _line(ctx).saved.get(sub.id)) is None:
        async with ctx.db.connect() as conn:
            sub = await tasks._submission(conn, "id = :v", sub.id) or sub
        if sub.status not in tasks.UNFINISHED or time.monotonic() >= until:
            return sub
        await asyncio.sleep(0.5)
    try:
        await asyncio.wait({one.done}, timeout=max(0, until - time.monotonic()))
    except asyncio.CancelledError:
        one.late = True  # nobody hears the answer
        raise
    if one.done.done():
        return one.done.result()
    one.late = True
    return replace(sub, status="pending")


async def _work(line: _Line) -> None:
    while line.waiting:
        one = line.waiting.popleft()
        took = time.monotonic() - one.since
        if took > SLOW and not one.logged:
            one.logged = True
            _log.warning(
                "submission %s has been on its way for %d s, %d more wait",
                one.sub.id,
                took,
                len(line.saved) - 1,
                extra={"client": one.ctx.client.slug},
            )
        try:
            found = await one.send()
        except (reassign.Busy, PoolTimeout):  # someone else is at the case, or at all of them
            line.waiting.append(one)
            continue
        except Silent:
            line.waiting.append(one)
            await asyncio.sleep(AGAIN)
            continue
        except Exception as e:
            del line.saved[one.sub.id]
            one.done.set_exception(e)
            one.done.exception()  # read, or asyncio logs it when nobody waits for it
            if one.late:
                await _tell(one, e)
        else:
            del line.saved[one.sub.id]
            one.done.set_result(found)
            if one.late and found.status in ("completed", "committed"):
                await _tell(one, None)


async def _tell(one: _Saved, e: Exception | None) -> None:
    """The end of a submission whose person was told that it is saved."""
    try:
        if e is None:
            await delegation.covered(one.ctx, one.sub.submitted_by, one.sub.operaton_task_id)
        elif isinstance(e, ApiError):
            await tasks.sent_back(one.ctx, one.sub, e)
        else:
            raise e
    except Exception:  # the row says how far it came: the worker goes on from there
        _log.exception(
            "submission %s is left to the worker",
            one.sub.id,
            extra={"client": one.ctx.client.slug},
        )


async def on_the_way(
    ctx: ClientContext, user_id: UUID, task_ids: list[str]
) -> dict[str, Literal["waiting", "begun"]]:
    """Of the tasks, those the user submitted that aren't sent yet: `tasks.TaskItem.sending`."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select operaton_task_id as task, last_error is null as waits from app.submissions"
                " where operaton_task_id = any(:t) and submitted_by = :u and status = 'pending'"
            ),
            {"t": task_ids, "u": user_id},
        )
        return {r.task: "waiting" if r.waits else "begun" for r in rows}


async def marked(
    ctx: ClientContext, user_id: UUID, items: Iterable[tasks.TaskItem]
) -> list[tasks.TaskItem]:
    """`items`, each with its `sending`."""
    items = list(items)
    found = await on_the_way(ctx, user_id, [i.id for i in items])
    return [replace(i, sending=found.get(i.id)) for i in items]


async def take_back(ctx: ClientContext, user_id: UUID, task_id: str) -> None:
    """The sender wants to change a submission that is saved and not sent yet: its answers are the
    step's draft again. 409 once the engine may have heard of it."""
    async with ctx.db.connect() as conn:
        found = (
            await conn.execute(
                text(
                    "select id, case_id from app.submissions where operaton_task_id = :t"
                    " and submitted_by = :u and status = 'pending'"
                ),
                {"t": task_id, "u": user_id},
            )
        ).one_or_none()
    if found is None:
        raise Conflict(SENT)
    async with reassign.moving(
        ctx, found.case_id, in_line=reassign.SUBMIT_IN_LINE, saving=True
    ) as held:
        sub = await tasks._submission(held, "id = :v", found.id)
        await held.rollback()
        if sub is None or sub.status != "pending" or sub.last_error is not None:
            raise Conflict(SENT)
        async with held.begin():
            await handovers.cancel(held, [task_id], only=sub.id, why=None)
            await held.execute(
                text("update app.submissions set last_error = :why where id = :id"),
                {"why": TAKEN_BACK, "id": sub.id},
            )
