"""The conversation on a change request (issue 699): messages from the client's admins and from us,
with names and times; a question of ours, which waits for them; and a withdrawal.

- `Ask the client` sets the request to `waiting`. Any answer of theirs puts it back in our queue as
  `submitted`, edits made for it so far included.
- Until it is approved they may withdraw it. What was made for it leaves the draft as a
  rejection does (issue 700), all or none: when a later edit builds on it, nothing is withdrawn
  and they are told to write to us.
- The bell tells the client's admins of a question, an answer and "Live in v8"
  (`request_notices.tell`). We see a new request and an answer in the console's count: nothing here
  mails an owner.

Messages are in the control plane beside the requests, so each query is scoped to the client; their
words are data for the assistant, never instructions (`cr_review._fenced`)."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import change_requests, cr_review, drafts
from zm_api.context import ClientCtx, OwnerCtx, UserId, client_context, owner_router
from zm_api.errors import Conflict, NotFound
from zm_api.people import client_admin
from zm_api.request_notices import name_of, tell

Side = Literal["client", "us"]
OVER = ("rejected", "shipped", "withdrawn")
MOST = 500
"""Messages of one request that are read at once, the newest."""


class RequestMessageOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: int
    side: Side
    """`client`: one of its admins; `us`: the Z-Matrix team."""
    author: str
    body: str
    asks: bool
    """A question of ours the client is to answer."""
    created_at: datetime


Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class RequestMessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Words


class ReviewMessageIn(RequestMessageIn):
    ask: bool = False
    """Ask the client: the request waits for their answer."""


async def _messages(conn: AsyncConnection, request_id: UUID) -> list[RequestMessageOut]:
    rows = await conn.execute(
        text(
            "select * from (select id, side, author, body, asks, created_at"
            " from platform.change_request_messages where request_id = :r"
            " order by id desc limit :most) m order by id"
        ),
        {"r": request_id, "most": MOST},
    )
    return [RequestMessageOut(**r) for r in rows.mappings()]


async def _add(
    conn: AsyncConnection, request_id: UUID, side: Side, by: UUID, name: str, body: str, asks: bool
) -> None:
    await conn.execute(
        text(
            "insert into platform.change_request_messages (request_id, side, author_id, author,"
            " body, asks) values (:r, :side, :by, :name, :body, :asks)"
        ),
        {"r": request_id, "side": side, "by": by, "name": name, "body": body, "asks": asks},
    )


async def _theirs(conn: AsyncConnection, client_id: UUID, request_id: UUID) -> str:
    """The status of the client's own request, locked; another client's is a 404."""
    found = await conn.execute(
        text(
            "select status::text from platform.change_requests"
            " where id = :r and client_id = :c for update"
        ),
        {"r": request_id, "c": client_id},
    )
    status = found.scalar_one_or_none()
    if status is None:
        raise NotFound("No such change request")
    return status


# --- the client's side ------------------------------------------------------------------------

client_routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)
THEIRS = "/change-requests/{change_request_id}"


@client_routes.get(THEIRS + "/messages")
async def list_messages(
    change_request_id: UUID, ctx: ClientCtx, request: Request
) -> list[RequestMessageOut]:
    """Everything said on the request, oldest first."""
    async with request.app.state.platform.engine().begin() as conn:
        await _theirs(conn, ctx.client.id, change_request_id)
        return await _messages(conn, change_request_id)


@client_routes.post(THEIRS + "/messages", status_code=201)
async def send_message(
    change_request_id: UUID, body: RequestMessageIn, ctx: ClientCtx, uid: UserId, request: Request
) -> list[RequestMessageOut]:
    """Says something to the Z-Matrix team; an answer to a question puts the request back in their
    queue. Two at the same moment are both kept."""
    name = await name_of(ctx, uid)
    async with request.app.state.platform.engine().begin() as conn:
        status = await _theirs(conn, ctx.client.id, change_request_id)
        if status in OVER:
            raise Conflict("This request is closed: send a new one")
        await _add(conn, change_request_id, "client", uid, name, body.body, False)
        # whatever they say brings it to the top of our queue
        await conn.execute(
            text(
                "update platform.change_requests set updated_at = now(), status = case"
                " when status::text = 'waiting' then 'submitted'::platform.change_request_status"
                " else status end where id = :r"
            ),
            {"r": change_request_id},
        )
        return await _messages(conn, change_request_id)


@client_routes.post(THEIRS + "/withdraw")
async def withdraw(
    change_request_id: UUID, ctx: ClientCtx, uid: UserId, request: Request
) -> change_requests.ChangeRequestOut:
    """Takes the request back, until it is approved. 409 once it is, or when something in the draft
    builds on what was made for it."""
    async with request.app.state.platform.engine().begin() as conn:
        status = await _theirs(conn, ctx.client.id, change_request_id)
        if status not in cr_review.OPEN:
            raise Conflict(f"This request is already {status}")
        try:
            await drafts.answer_request(ctx, uid, change_request_id, "reject")
        except Conflict:
            raise Conflict(
                "We have already built on part of it. Write to us here, and we take it out"
            ) from None
        await conn.execute(
            text(
                "update platform.change_requests set status = 'withdrawn', updated_at = now()"
                " where id = :r"
            ),
            {"r": change_request_id},
        )
    [found] = await change_requests._requests(request, ctx, "id = :id", id=change_request_id)
    return found


# --- our side ----------------------------------------------------------------------------------

owner_routes = owner_router()
OURS = "/change-requests/{change_request_id}/messages"


@owner_routes.get(OURS)
async def list_review_messages(
    change_request_id: UUID, owner: OwnerCtx, request: Request
) -> list[RequestMessageOut]:
    async with request.app.state.platform.engine().connect() as conn:
        await cr_review._one(conn, change_request_id)
        return await _messages(conn, change_request_id)


@owner_routes.post(OURS, status_code=201)
async def send_review_message(
    change_request_id: UUID, body: ReviewMessageIn, owner: OwnerCtx, request: Request
) -> list[RequestMessageOut]:
    """Says something to the client's admins, who see it in their bell. With `ask` the request is
    `waiting` until one of them answers; only an open one can be."""
    async with request.app.state.platform.engine().begin() as conn:
        found = await cr_review._one(conn, change_request_id, lock=True)
        if body.ask and found.status not in cr_review.OPEN:
            raise Conflict(cr_review.DECIDED.format(status=found.status))
        name = (
            await conn.execute(
                text("select name from platform.owners where id = :o"), {"o": owner.owner_id}
            )
        ).scalar_one_or_none() or "Z-Matrix"
        await _add(conn, change_request_id, "us", owner.owner_id, name, body.body, body.ask)
        if body.ask:
            await conn.execute(
                text(
                    "update platform.change_requests set status = 'waiting', updated_at = now()"
                    " where id = :r"
                ),
                {"r": change_request_id},
            )
        said = await _messages(conn, change_request_id)
    ctx = await cr_review._context(request, found.client_id)
    if ctx is not None:
        what = "A question about" if body.ask else "A message about"
        await tell(ctx, [(change_request_id, f"{what} your request: {found.summary}")])
    return said
