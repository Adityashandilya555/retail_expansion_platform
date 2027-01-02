"""Changed flows: a client admin asks for a change by drawing it.

The admin has one working copy (`platform.flow_copies`): the live release and their edits on top.
Our assistant (`POST /app/admin/workflow/ask`) and their own Claude (`zm_api.client_mcp`) edit it
with some of the agent's tools (`TOOLS`), which check an edit exactly as they check the owner's.
The draft is never read or written, so nothing here can change what the owner is working on, and
nothing is live. Sending turns the copy into a change request of kind `change_flow` (its payload:
the release it was made on, each edit in words, and the JSON patch), which an owner reviews, puts
in the draft and publishes (`zm_api.cr_review`).

When a release is published meanwhile, the edits move onto it if it didn't change the same places
(`zm_api.rebase`); else the admin starts over.
"""

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from typing import Annotated, Any, Literal
from uuid import UUID

import anthropic
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from zm_api import drafts, releases, request_notices, settings
from zm_api.agent import tools
from zm_api.agent.loop import BETAS, PROMPTS, admin_client
from zm_api.change_requests import _COLUMNS, ChangeRequestOut
from zm_api.context import ClientContext, ClientCtx, UserId, client_context
from zm_api.errors import (
    Conflict,
    FieldError,
    NotFound,
    ServiceUnavailable,
    TooManyRequests,
    UnprocessableContent,
)
from zm_api.people import client_admin
from zm_api.rebase import Moved, rebased
from zm_schema.versioning import upgrade

log = logging.getLogger("zm_api.flow_requests")

Doc = dict[str, Any]
KIND = "change_flow"
MAX_EDITS = 300
MAX_SIZE = 400_000  # characters of JSON: one admin's edits in the table every client shares

TOOLS = frozenset(
    # reads, each of the working copy only
    "get_overview get_flow get_task get_form get_rule_table explain_flow list_field_types"
    " test_condition next_steps"
    # flows and their stages
    " add_flow update_flow set_flow_start set_schedule add_date_rule update_date_rule"
    " remove_date_rule add_stage update_stage remove_stage set_after"
    # steps
    " add_task add_step update_task move_task remove_task add_wait add_decision update_decision"
    " add_parallel add_for_each add_lane remove_lane remove_step_block set_performer"
    " set_approval_chain set_outcomes set_routes set_skip_if set_sla set_show"
    # their forms
    " add_field update_field arrange_form add_document_slot update_document_slot add_list"
    " update_list apply_batch".split()
)
"""The agent's tools a client may use: flows, steps and their forms. Not who is in the company
(departments, levels, roles), the app's pages and menu, templates, other clients' releases, or
anything that reads the draft."""

NOTHING_LIVE = "Nothing is published yet, so there's nothing to change"
MOVED = (
    "Version {now} was published after these changes were started, and it changed the same"
    " place. Start over to change the new version."
)
NO_EDITS = "Nothing is changed yet"


# --- the working copy ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Live:
    version: int
    published_at: datetime
    doc: Doc
    published: list[Doc]
    """Every release's fields: what a change is checked against."""


@dataclass(frozen=True)
class State:
    live: Live
    edits: list[Doc]
    doc: Doc

    @property
    def patch(self) -> list[Doc]:
        return _ops(self.edits)


@dataclass(frozen=True)
class Applied:
    id: int
    after_sha256: str


def _ops(edits: list[Doc]) -> list[Doc]:
    return [op for e in edits for op in e["patch"]]


def _sha(doc: Doc) -> str:
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


async def live(ctx: ClientContext) -> Live:
    """The published workflow; 409 before the first publish."""
    async with ctx.db.connect() as conn:
        release = await releases.active_release(conn)
        published = await releases.published_fields(conn)
    if release is None:
        raise Conflict(NOTHING_LIVE)
    doc = upgrade(dict(release.workflow))  # as stored by an older schema (#214)
    return Live(release.version, release.published_at, doc, published)


async def published(ctx: ClientContext, version: int) -> Doc:
    async with ctx.db.connect() as conn:
        doc = await releases.workflow_of(conn, version)
    if doc is None:
        raise NotFound(f"No release v{version}")
    return upgrade(doc)


class FlowCopy:
    """One client admin's working copy; a `context.WorkingCopy` for the agent's tools."""

    def __init__(self, platform: AsyncEngine, ctx: ClientContext, user: UUID) -> None:
        self._platform, self._ctx = platform, ctx
        self._key = {"c": ctx.client.id, "u": user}

    async def _stored(self, conn: AsyncConnection, lock: bool = False) -> tuple[int, list[Doc]]:
        row = await conn.execute(
            text(
                "select base_version, edits from platform.flow_copies where client_id = :c"
                " and user_id = :u" + (" for update" if lock else "")
            ),
            self._key,
        )
        found = row.one_or_none()
        return (0, []) if found is None else (found[0], found[1])

    async def _on(self, now: Live, base_version: int, edits: list[Doc]) -> State:
        """The edits on the live release: Conflict if it changed where they point."""
        if not edits:
            return State(now, [], now.doc)
        if base_version == now.version:
            return State(now, edits, drafts._apply(now.doc, _ops(edits)))
        base = await published(self._ctx, base_version)
        try:
            return State(now, edits, rebased(_ops(edits), base, now.doc))
        except Moved:
            raise Conflict(MOVED.format(now=now.version)) from None

    async def state(self) -> State:
        async with self._platform.connect() as conn:
            stored = await self._stored(conn)
        return await self._on(await live(self._ctx), *stored)

    async def changes(self) -> list[str]:
        """Each edit in words, even when they no longer fit the live release."""
        async with self._platform.connect() as conn:
            return [e["summary"] for e in (await self._stored(conn))[1]]

    async def read(self) -> tuple[Doc, str]:
        doc = (await self.state()).doc
        return doc, _sha(doc)

    async def apply(
        self,
        tool: str,
        patch: Callable[[Doc], list[Doc]],
        summary: str,
        draft_sha256: str | None,
    ) -> Applied | None:
        now = await live(self._ctx)
        async with self._platform.begin() as conn:
            # the first edit needs a row too, to lock: two at once go one after the other
            await conn.execute(
                text(
                    "insert into platform.flow_copies (client_id, user_id, base_version)"
                    " values (:c, :u, :v) on conflict do nothing"
                ),
                {**self._key, "v": now.version},
            )
            state = await self._on(now, *await self._stored(conn, lock=True))
            if draft_sha256 is not None and draft_sha256 != _sha(state.doc):
                raise Conflict(drafts.STALE)
            ops = patch(state.doc)
            after, _ = drafts.patched(state.doc, ops, now.published)
            if after == state.doc:
                return None
            edits = [*state.edits, {"summary": summary, "patch": ops}]
            body = json.dumps(edits)
            if len(edits) > MAX_EDITS or len(body) > MAX_SIZE:
                raise UnprocessableContent("That's too much for one request: send this one first")
            await self._save(conn, now.version, body)
        return Applied(len(edits), _sha(after))

    async def _save(self, conn: AsyncConnection, version: int, edits: str) -> None:
        await conn.execute(
            text(
                "update platform.flow_copies set base_version = :v, edits = cast(:e as jsonb),"
                " updated_at = now() where client_id = :c and user_id = :u"
            ),
            {**self._key, "v": version, "e": edits},
        )

    async def undo(self) -> str:
        """Takes the last edit back; answers what it was."""
        async with self._platform.begin() as conn:
            version, edits = await self._stored(conn, lock=True)
            if not edits:
                raise Conflict("Nothing to undo")
            await self._save(conn, version, json.dumps(edits[:-1]))
        return edits[-1]["summary"]

    async def discard(self, conn: AsyncConnection | None = None) -> None:
        gone = text("delete from platform.flow_copies where client_id = :c and user_id = :u")
        if conn is not None:
            await conn.execute(gone, self._key)
            return
        async with self._platform.begin() as own:
            await own.execute(gone, self._key)

    async def send(self, note: str | None) -> ChangeRequestOut:
        """The copy as a change request, and the copy gone: 409 with nothing changed, 422 when the
        live release has made a change invalid since it was drawn."""
        now = await live(self._ctx)
        name = await request_notices.name_of(self._ctx, self._key["u"])
        async with self._platform.begin() as conn:
            state = await self._on(now, *await self._stored(conn, lock=True))
            if not state.edits:
                raise Conflict(NO_EDITS)
            found = problems(state)
            if found:
                raise UnprocessableContent("The changed workflow doesn't pass the checks", found)
            payload = {
                "kind": KIND,
                "base_version": now.version,
                "changes": [e["summary"] for e in state.edits],
                "patch": state.patch,
            }
            row = await conn.execute(
                text(
                    "insert into platform.change_requests (client_id, submitted_by, submitted_name,"
                    f" kind, payload, note) values (:c, :u, :name, '{KIND}',"
                    " cast(:payload as jsonb), :note)"
                    f" returning {_COLUMNS}"
                ),
                {**self._key, "name": name, "payload": json.dumps(payload), "note": note},
            )
            stored = ChangeRequestOut(**row.mappings().one())
            await self.discard(conn)
        return stored


def problems(state: State) -> list[FieldError]:
    """What the changes break that the live release didn't. Each edit was checked when it was made;
    this matters once a newer release is under them. And what they left empty (issue 536): a copy
    may hold a stage with no step while it is drawn, a request may not."""
    try:
        drafts.patched(state.live.doc, state.patch, state.live.published)
    except UnprocessableContent as e:
        return list(e.errors or [FieldError(path="", message=e.detail or "It isn't valid")])
    return drafts._errors(drafts.empty_errors(state.doc))


async def call(
    platform: AsyncEngine, ctx: ClientContext, user: UUID, name: str, args: Any
) -> dict[str, Any]:
    """One of `TOOLS` on the admin's working copy; any other is refused, inside a batch too."""
    asked = [name]
    if name == "apply_batch" and isinstance(args, dict) and isinstance(args.get("ops"), list):
        asked += [op.get("tool") if isinstance(op, dict) else None for op in args["ops"]]
    for tool in asked:
        if tool not in TOOLS:
            return {"ok": False, "summary": f"No tool '{tool}' here"}
    # no `sources`: never another client's release or a saved template
    mine = replace(ctx, sources=None, working=FlowCopy(platform, ctx, user))
    return await tools.call(mine, user, name, args)


# --- our assistant -------------------------------------------------------------------------------

ROUNDS = 12  # calls of Claude for one message
SECONDS = 90.0  # no new call after this long: the page waits for the answer
MAX_TOKENS = 16_000  # per call: the reply and its thinking
CANT = "I can't help with that one. Describe it on Change requests and we'll look at it."
CUT = "I've drawn part of it. Say “go on” and I'll finish the rest."
UNAVAILABLE = "The assistant isn't available right now. Ask for the change on Change requests."


@cache
def prompt() -> str:
    return (PROMPTS / "change_flow.md").read_text().strip()


@cache
def definitions() -> list[Doc]:
    """`TOOLS` as the Messages API takes them; none strict (past its cap), each call is checked."""
    return [{**d, "strict": False} for d in tools.definitions() if d["name"] in TOOLS]


async def answer(
    client: anthropic.AsyncAnthropic,
    use: Callable[[str, Any], Any],
    messages: list[Doc],
    allow: Callable[[], bool] = lambda: True,
) -> str:
    """Claude works on the copy through `use(name, args)` until it has nothing left to do; its
    words. `allow` charges each call after the first to the admin's limit."""
    started, words = time.monotonic(), ""
    for n in range(ROUNDS):
        if n and (time.monotonic() - started > SECONDS or not allow()):
            return CUT
        reply = await client.beta.messages.create(
            model=settings.agent_model(),
            max_tokens=MAX_TOKENS,
            system=prompt(),
            tools=definitions(),
            tool_choice={"type": "auto"},
            output_config={"effort": "medium"},
            cache_control={"type": "ephemeral"},
            betas=BETAS,
            fallbacks="default",
            messages=messages,
        )
        if reply.stop_reason in ("refusal", "max_tokens"):  # its tool calls may be cut short
            return CANT
        words = " ".join(b.text for b in reply.content if b.type == "text").strip()
        results = []
        for block in reply.content:
            if block.type == "tool_use":
                found = await use(block.name, block.input)
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(found, default=str),
                        "is_error": not found.get("ok", False),
                    }
                )
        if not results:
            return words or "Done."
        # the reply goes back unchanged (thinking and fallback blocks too) with every result
        messages = [
            *messages,
            {"role": "assistant", "content": reply.content},
            {"role": "user", "content": results},
        ]
    return words or CUT


# --- API: /app/admin/workflow --------------------------------------------------------------------


class ChangedFlow(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    workflow: dict[str, Any]
    """The live workflow with the changes."""
    changes: list[str]
    """Each edit in words, oldest first."""
    problems: list[FieldError]
    """Why it can't be sent as it is; empty when it can."""


class WorkflowOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    version: int
    published_at: datetime
    workflow: dict[str, Any]
    """What runs today."""
    changed: ChangedFlow | None
    """What this admin is changing and hasn't sent, drawn here or by their own Claude."""


class Said(BaseModel):
    model_config = ConfigDict(extra="forbid")

    who: Literal["me", "assistant"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    messages: list[Said] = Field(min_length=1, max_length=20)
    """The conversation so far, the new message last: the page keeps it, we don't."""


class AskOut(WorkflowOut):
    reply: str


class SendIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    """Why, for the reviewer."""


class RequestedFlow(BaseModel):
    version: int
    before: dict[str, Any]
    after: dict[str, Any]


routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)


def _copy(request: Request, ctx: ClientContext, uid: UUID) -> FlowCopy:
    return FlowCopy(request.app.state.platform.engine(), ctx, uid)


async def _out(mine: FlowCopy, ctx: ClientContext) -> WorkflowOut:
    try:
        state = await mine.state()
    except Conflict as e:
        now = await live(ctx)  # nothing published: this one's the 409
        why = [FieldError(path="", message=e.detail or "")]
        changed = ChangedFlow(workflow=now.doc, changes=await mine.changes(), problems=why)
        return WorkflowOut(
            version=now.version, published_at=now.published_at, workflow=now.doc, changed=changed
        )
    now = state.live
    changed = None
    if state.edits:
        changed = ChangedFlow(
            workflow=state.doc,
            changes=[e["summary"] for e in state.edits],
            problems=problems(state),
        )
    return WorkflowOut(
        version=now.version, published_at=now.published_at, workflow=now.doc, changed=changed
    )


@routes.get("/workflow")
async def get_workflow(ctx: ClientCtx, uid: UserId, request: Request) -> WorkflowOut:
    """The whole published workflow, and this admin's unsent changes; 409 before the first
    publish."""
    return await _out(_copy(request, ctx, uid), ctx)


@routes.post("/workflow/ask")
async def ask(body: AskIn, ctx: ClientCtx, uid: UserId, request: Request) -> AskOut:
    """Our assistant draws what the admin describes on their working copy. Nothing is sent: the
    admin looks at it and sends it, or throws it away. 503 when Claude can't answer."""
    if body.messages[-1].who != "me":
        raise UnprocessableContent("The last message is yours")
    await live(ctx)
    claude = admin_client(request)
    limit, key = request.app.state.flow_limit, f"{ctx.client.id}/{uid}"
    if not limit.allow(key):
        raise TooManyRequests(retry_after=300)
    engine = request.app.state.platform.engine()
    messages: list[Doc] = [
        {"role": "user" if m.who == "me" else "assistant", "content": m.text} for m in body.messages
    ]
    try:
        reply = await answer(
            claude,
            lambda name, args: call(engine, ctx, uid, name, args),
            messages,
            lambda: limit.allow(key),
        )
    except anthropic.AnthropicError as e:  # unreachable or out of credit
        log.exception("changed-flow assistant failed", extra={"client": ctx.client.slug})
        raise ServiceUnavailable(UNAVAILABLE) from e
    out = await _out(_copy(request, ctx, uid), ctx)
    return AskOut(**out.model_dump(), reply=reply)


@routes.post("/workflow/send", status_code=201)
async def send(body: SendIn, ctx: ClientCtx, uid: UserId, request: Request) -> ChangeRequestOut:
    """The changes as a change request for review; the live workflow stays as it is."""
    return await _copy(request, ctx, uid).send(body.note or None)


@routes.delete("/workflow/changes", status_code=204)
async def discard(ctx: ClientCtx, uid: UserId, request: Request) -> None:
    """Throw the unsent changes away."""
    await _copy(request, ctx, uid).discard()


@routes.get("/change-requests/{change_request_id}/workflow")
async def requested(change_request_id: UUID, ctx: ClientCtx, request: Request) -> RequestedFlow:
    """A sent changed flow, drawn: the release it was made on and that release with the changes.
    404 for another client's request, or one of another kind."""
    async with request.app.state.platform.engine().connect() as conn:
        row = await conn.execute(
            text(
                "select payload from platform.change_requests where id = :id and client_id = :c"
                f" and kind = '{KIND}'"
            ),
            {"id": change_request_id, "c": ctx.client.id},
        )
        payload = row.scalar_one_or_none()
    if payload is None:
        raise NotFound("No such change request")
    before = await published(ctx, payload["base_version"])
    after = drafts._apply(before, payload["patch"])
    return RequestedFlow(version=payload["base_version"], before=before, after=after)
