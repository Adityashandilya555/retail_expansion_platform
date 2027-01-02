"""`/app/tasks/{id}/more-time`, `/app/more-time/{id}/answer` and `/app/attention` (issue 720): the
HTTP side of `zm_api.more_time` and `zm_api.my_attention`."""

from dataclasses import replace
from datetime import UTC, datetime
from datetime import date as day
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from zm_api import more_time, my_attention
from zm_api.context import ClientCtx, UserId, client_router
from zm_api.errors import Conflict
from zm_api.people import client_admin

routes = client_router()

Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Days = Annotated[int, Query(ge=1, le=730)]
Does = Literal[
    "approve", "reject", "send_back", "outcome", "end_stage", "reject_case", "close_case"
]


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class MoreTimeWhen(_Model):
    days: int | None = None
    """So many days from today."""
    date: day | None = None
    """Or that day: the step is due when it ends."""
    skip_days_off: bool = False
    """`days` are working days: weekends and the client's holidays aren't counted."""

    @model_validator(mode="after")
    def _one(self) -> "MoreTimeWhen":
        if (self.days is None) == (self.date is None):
            raise ValueError("give days or a date, and not both")
        if self.days is not None and not 1 <= self.days <= 730:
            raise ValueError("days: 1 to 730")
        return self

    def ask(self) -> more_time.Ask:
        return more_time.Ask(self.skip_days_off, self.days, self.date)


class MoreTimeIn(MoreTimeWhen):
    reason: Words


class MoreTimeAnswer(_Model):
    yes: bool
    when: MoreTimeWhen | None = None
    """Another date than the one asked for, e.g. fewer days."""
    note: Words | None = None
    """Why; required for a no."""

    @model_validator(mode="after")
    def _why(self) -> "MoreTimeAnswer":
        if not self.yes and self.note is None:
            raise ValueError("note: say why")
        return self


class MoreTimeAgreed(_Model):
    due: datetime
    """The agreed date."""
    was: datetime
    """When it was due before anyone gave it more time."""
    by_name: str | None
    reason: str
    checking: bool
    """Saved, and the step may have ended meanwhile: known within a minute or so."""


class MoreTimeRequest(_Model):
    id: UUID
    by_name: str | None
    mine: bool
    """I asked for it."""
    reason: str
    due: datetime
    days: int
    answer_by: datetime | None
    """Who was asked has until then; after that the next in line, and then the step's own ending.
    Null: nobody is waited for, or the worker is behind and hasn't asked the next one yet."""
    may_answer: bool


class MoreTimeOut(_Model):
    due: datetime | None
    ending: datetime | None
    """When the step ends by itself, as things are."""
    ending_does: Does | None = None
    why_not: str | None
    """Why it can't be given more time at all; null: it can."""
    may: bool
    """I may give it, or ask for it."""
    left: int | None
    """How many more days I may give myself; null: no limit. 0: whatever I send is a request."""
    skip_days_off: bool
    """Whether its own deadline counts working days: the choice to start with."""
    on_hold: bool
    agreed: MoreTimeAgreed | None
    request: MoreTimeRequest | None
    """The one that waits for an answer."""


class MoreTimePreview(_Model):
    due: datetime
    """When it will be due."""
    days: int
    """How many days more that is."""
    ending: datetime | None
    ending_does: Does | None = None
    gives: bool
    """Sending it gives it; else it is asked of `deciders`."""
    deciders: list[str]
    handed_on: bool
    """An escalation happened already: more time doesn't take that back."""
    moves_with_hold: bool
    """The case is on hold and its clock stands still: the date moves on with the rest of it."""


class MoreTimeSent(_Model):
    state: Literal["asked", "agreed", "done", "refused", "too_late"]
    """`agreed`: saved, and the step may have ended meanwhile (checking). `too_late`: it had."""
    due: datetime
    deciders: list[str] = []


class MyAttentionItem(_Model):
    kind: my_attention.Kind
    """`decide`: a request for more time waits for me. `ending`: the step ends by itself within a
    day. `late`. `not_taken`: nobody took it for a working day. `asked`: my request waits."""
    task_id: str
    name: str
    item: str | None
    case_code: str
    flow: str
    stage: str | None
    mine: bool
    """I hold it."""
    due: datetime | None
    ending: datetime | None
    """When the step ends by itself; of a request: if nobody gives more time."""
    ending_does: Does | None = None
    request: MoreTimeRequest | None


class MyAttentionCount(_Model):
    decide: int
    """Requests for more time that wait for my decision."""


class MoreTimeCount(_Model):
    open: int
    """Open steps with an agreed date."""
    month: int
    """Steps given more time in the last 30 days."""


def _request(x: more_time.Extension, me: UUID, by: str | None, may: bool) -> MoreTimeRequest:
    return MoreTimeRequest(
        id=x.id,
        by_name=by,
        mine=x.asked_by == me,
        reason=x.reason,
        due=x.new_due,
        days=x.days,
        answer_by=x.answer_by if x.answer_by and x.answer_by > datetime.now(UTC) else None,
        may_answer=may,
    )


@routes.get("/tasks/{task_id}/more-time")
async def get_more_time(ctx: ClientCtx, user: UserId, task_id: str) -> MoreTimeOut:
    """An open step's deadline, who moved it, and what I may do about it (issue 720)."""
    seen = await more_time.look(ctx, user, task_id)
    step, given = seen.step, seen.step.agreed
    async with ctx.db.connect() as conn:
        who = {u for x in (given, step.asked) if x for u in (x.asked_by, x.decided_by) if u}
        names = await more_time.names(conn, who)
    may_answer = await more_time.may_answer(seen)
    for x in (given, step.asked):  # whoever asked may hold it
        if x and seen.unnamed and not may_answer and x.asked_by != user:
            names.pop(x.asked_by, None)
    agreed = given and MoreTimeAgreed(
        due=seen.due or given.new_due,
        was=given.first_due,
        by_name=names.get(given.decided_by) if given.decided_by else None,
        reason=given.reason,
        checking=given.state == "agreed",
    )
    return MoreTimeOut(
        due=seen.due,
        ending=None if seen.why_not == more_time.SECRET_DATE else await step.ending(),
        ending_does=step.does,  # type: ignore[arg-type]
        why_not=seen.why_not,
        may=seen.may_ask,
        left=seen.left,
        skip_days_off=step.sla is not None and step.sla.count == "working",
        on_hold=step.on_hold,
        agreed=agreed or None,
        request=_request(
            replace(step.asked, answer_by=step.answer_by()),
            user,
            names.get(step.asked.asked_by),
            may_answer,
        )
        if step.asked
        else None,
    )


@routes.get("/tasks/{task_id}/more-time/preview")
async def preview_more_time(
    ctx: ClientCtx,
    user: UserId,
    task_id: str,
    days: Days | None = None,
    date: day | None = None,
    skip_days_off: bool = False,
) -> MoreTimePreview:
    """The exact due date and ending a choice makes, and whether I give it or ask for it: shown
    before anyone confirms. Refusals are those of the real one. While a request waits it shows what
    answering with that date gives."""
    if (days is None) == (date is None):
        raise Conflict("Pick days or a date")
    seen = await more_time.look(ctx, user, task_id)
    chosen = await more_time.choose(
        seen, more_time.Ask(skip_days_off, days, date), answers=await more_time.may_answer(seen)
    )
    async with ctx.db.connect() as conn:
        names = await more_time.names(conn, chosen.deciders)
    return MoreTimePreview(
        due=chosen.new.due,
        days=chosen.new.days,
        ending=chosen.new.ending,
        ending_does=seen.step.does,  # type: ignore[arg-type]
        gives=chosen.gives,
        deciders=sorted(names.values()),
        handed_on=seen.due is not None and seen.step.handed_on(seen.due),
        moves_with_hold=seen.step.on_hold and seen.step.stops,
    )


@routes.post("/tasks/{task_id}/more-time")
async def give_more_time(
    ctx: ClientCtx, user: UserId, task_id: str, body: MoreTimeIn
) -> MoreTimeSent:
    """Gives an open step a new due date, or asks whoever decides for it. 403 for someone who can do
    neither, 409 when it can't be moved or changed meanwhile, 422 for a date that gives no more time
    or more than anyone may give."""
    row, _ = await more_time.give(ctx, user, task_id, body.ask(), body.reason)
    async with ctx.db.connect() as conn:
        names = await more_time.names(conn, row.told)
    return MoreTimeSent(state=row.state, due=row.new_due, deciders=sorted(names.values()))


@routes.post("/more-time/{request}/answer")
async def answer_more_time(
    ctx: ClientCtx, user: UserId, request: UUID, body: MoreTimeAnswer
) -> MoreTimeSent:
    """Yes, yes to another date, or no with a reason. 403 when it isn't mine to answer, 409 once it
    was answered, its step ended or changed."""
    said = more_time.Answer(body.yes, body.when.ask() if body.when else None, body.note)
    row = await more_time.answer(ctx, user, request, said)
    return MoreTimeSent(state=row.state, due=row.new_due)


@routes.get("/attention")
async def my_needs_attention(ctx: ClientCtx, user: UserId) -> list[MyAttentionItem]:
    """What waits for me: requests to decide, steps late, about to end or not taken, and what I
    asked (issue 720)."""
    return [
        MyAttentionItem(
            kind=i.kind,
            task_id=i.task.id,
            name=i.task.name,
            item=i.task.item,
            case_code=i.task.case_code,
            flow=i.task.flow,
            stage=i.task.stage,
            mine=i.mine,
            due=i.task.due,
            ending=i.ending,
            ending_does=i.does,  # type: ignore[arg-type]
            request=_request(i.request, user, i.asker, i.kind == "decide") if i.request else None,
        )
        for i in await my_attention.items(ctx, user)
    ]


@routes.get("/attention/count")
async def count_my_attention(ctx: ClientCtx, user: UserId) -> MyAttentionCount:
    """How many requests wait for my decision, for the menu."""
    found = await my_attention.waiting(ctx, user)
    return MyAttentionCount(decide=sum(w.kind == "decide" for w in found))


@routes.get("/admin/attention/more-time")
async def count_more_time(
    ctx: ClientCtx, _: Annotated[UUID, Depends(client_admin)]
) -> MoreTimeCount:
    """How many steps were given more time (issue 720), for the client admin."""
    found = await my_attention.extended(ctx)
    return MoreTimeCount(open=found.open, month=found.month)
